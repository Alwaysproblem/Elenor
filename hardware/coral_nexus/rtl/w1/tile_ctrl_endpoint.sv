// tile_ctrl_endpoint.sv — C040a (W1-03) real Tile CTRL/EVENT endpoint.
//
// Tile side of the sealed C017 CTRL/EVENT links (same per-channel complete
// 17 x 64-bit frame transport as the C025 C ABI: CTRL G2T/T2G, EVENT T2G). It
// is the ONLY writer of the Tile's admission and retirement owners:
//
//   arena_ledger (with its real slot_frame)  HOLD / PREPARE / COMMIT /
//                                            COMPENSATE / RETIRE / COMPLETION_ACK
//   terminal_store                           START / DRAIN / RETIRE / FINISH
//   reset_endpoint                           RUN_BEGIN and every RESET_PHASE_REQ
//
// Nothing here decides a resource or an outcome by itself: every ACK and every
// RESOURCE_UPDATE is produced when the real owner has answered and carries
// that owner's post-operation values.
//
// Owned G2T messages (CTRL): TASK_PLAN, TASK_COMMIT, TASK_BIND_DESC,
// TASK_BIND, TASK_COMMIT_FINAL, TICKET_ROLLBACK, CANCEL_TASK, RETIRE,
// RUN_BEGIN, RESET_PHASE_REQ. Any other inbound frame (QUERY_CAPS,
// GATE_NOTIFY, POISON, EVENT_NOTIFY, ...) is handed to the Tile top on the
// passthrough port with backpressure; it is never read as lifecycle traffic.
//
// Transaction rules
//   * TASK_PLAN takes no resource. It reserves one entry of the bounded
//     ticket table; a full table answers ACK(WAIT, WAIT_CONTROL_RESOURCE).
//   * TASK_COMMIT is the hold request. Its 64-bit ctx_slot / ctx_generation /
//     l1_reserved_bytes / l1_stripe_bytes are judged BEFORE any of them is
//     narrowed. The hold is the compiler layout: BANK_COUNT uniform records of
//     reserved_bytes / BANK_COUNT, placed first-fit by the real ledger. The
//     ledger's own answer becomes the ACK: OK -> HOLD_READY, capacity waits ->
//     WAIT(reason), occupied slot -> WAIT(WAIT_SLOT), generation reuse ->
//     STALE, anything else -> FAULT.
//   * TASK_BIND_DESC records are stored per Context slot in index order and
//     are immutable. A record must be the NEXT index of a hold whose table is
//     still open, carry legal booleans, permit the side it moves (dir_in reads
//     the external binding: readable; !dir_in writes it: writable), and both
//     extents must hold wraparound-safe. Any other owner-matched record
//     latches the table's bind error.
//   * TASK_BIND closes the table: identity well-formed (program_id, version
//     and the whole package hash nonzero) and desc_count == stored records
//     (zero for a launch without descriptors). ACCEPTED is sent only after the
//     real Frame accepted those records as its layout (ledger PREPARE). It is
//     registered metadata, never a residency or execution proof. A refused
//     bind changes nothing: the hold stays compensable.
//   * TASK_COMMIT_FINAL needs the closed table and the full hold identity.
//     It is the one irreversible step: ledger COMMIT assigns the Arena
//     generation. The Task starts in the terminal store only when that COMMIT
//     completed AND the ACK(ACCEPTED) actually fired on the link. A replayed
//     FINAL is re-ACKed and nothing happens a second time.
//   * TICKET_ROLLBACK is valid before FINAL only. It is answered COMPENSATED
//     only after the real release (ledger COMPENSATE, or nothing for a ticket
//     that never held). After FINAL it is answered FAULT and releases nothing.
//   * RETIRE is honored only for the exact Task/Context/tile AND the exact
//     Arena generation this Tile reported, and only after the terminal store
//     observed its own RETIRE_READY fire. A matched RETIRE closes the Arena
//     through the real bank invalidations; TASK_COMPLETION follows only when
//     that reclamation completed and the W4 closure fact is present. Parent
//     resources stay with the Python Group. A matched RETIRE is also the
//     Tile's physical retirement fact (ctx_retired_o, below).
//
// RESOURCE_UPDATE sequencing (EVENT T2G). `version` is this Tile's pool
// version: it changes only when the real ledger changed physical capacity.
//   cold reset                      version 0
//   HOLD established                version+1, arena_alloc_gen 0
//   FINAL COMMIT done               version+1, arena_alloc_gen = the Arena gen
//   ROLLBACK released               version+1, arena_alloc_gen 0
//   RETIRE released (capacity)      version+1, no report: the slot is still
//                                   the live Task's until its terminal fired
//   COMMIT on a stale pool version  no change; report (current version, the
//                                   slot's last Arena generation), no hold
// Every report carries the Context generation of the hold that produced it.
//
// EXEC_DRAINED is a conjunction of distinct owner facts, none tied inside:
// the helper's TASK_RET STOP for the exact owner, native backend drained
// (generation-qualified), no pending launch, W6 idle, W4 old in-flight clear
// and region ended. This endpoint is the ONE owner of a pending STOP: an
// offered STOP is consumed the cycle it is offered (task_ret_ready_o) and
// latched on the started Task whose full owner it names; task_ret_reject_o
// tells the helper that nothing was accepted (no started Task has that owner,
// or that Task already holds a STOP) so it answers RSP_FAULT itself. The
// terminal DRAIN is issued only when the latched STOP and every fact hold: a
// helper "offered" or "accepted" is not a drain. Program READY and the fetch
// gate are facts of the Tile top and stay separate from "accepted":
// ctx_accepted_o is the started Task; ctx_executable_o additionally needs
// program_ready_i, fetch_gate_open_i and an unfrozen Tile.
`timescale 1ns/1ps
module tile_ctrl_endpoint
  import c033_event_pkg::*;
  import c034_reset_pkg::*;
  import c029_params_pkg::*;
  import c040_endpoint_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = c029_params_pkg::C2_CONTEXTS,
  parameter word_t TILE_ID = 64'd0,
  parameter int unsigned ACTIVE_PROFILE_IDX = 0,
  // Private bounds of this endpoint: transport storage, not protocol
  // capacities. No sealed value exists for any of them, so the Tile top
  // passes the target's numbers; the defaults only mirror what the current
  // DRAFT exploration model uses (protocol/channel_budgets.yaml:
  // transaction_capacity.dispatch_capacity = 16; the channel credit ledger is
  // `derived`, so the FIFO depths are unsourced storage bounds). A full ticket
  // table answers WAIT(WAIT_CONTROL_RESOURCE), a finite wait.
  parameter int unsigned TICKET_ENTRIES = 16,
  // Launch descriptor records per Context slot: one Frame slot each.
  parameter int unsigned DESC_SLOTS = c029_params_pkg::SLOT_COUNT,
  parameter int unsigned CTRL_FIFO_DEPTH = 8,
  parameter int unsigned EVENT_FIFO_DEPTH = 8,
  localparam int unsigned BANKS = c029_params_pkg::BANK_COUNT,
  localparam int unsigned SLOTS = c029_params_pkg::SLOT_COUNT,
  localparam int unsigned BYTE_AW = $clog2(c029_params_pkg::BANK_BYTES) + 1,
  localparam int unsigned ADDR_AW = $clog2(BANKS * c029_params_pkg::BANK_BYTES) + 1,
  localparam int unsigned SLOT_AW = (SLOTS <= 1) ? 1 : $clog2(SLOTS),
  localparam int unsigned CTX_AW = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  localparam int unsigned BANK_AW = (BANKS <= 1) ? 1 : $clog2(BANKS),
  localparam int unsigned BANK_IDX_W = (BANKS <= 1) ? 1 : $clog2(BANKS),
  localparam int unsigned BANK_ADDR_W = (c029_params_pkg::BANK_BYTES <= 1) ? 1 : $clog2(c029_params_pkg::BANK_BYTES),
  localparam int unsigned BANK_LEN_W = $clog2(c029_params_pkg::BANK_BYTES + 1),
  localparam int unsigned DESC_AW = (DESC_SLOTS <= 1) ? 1 : $clog2(DESC_SLOTS),
  localparam int unsigned DESC_W = $bits(launch_desc_t),
  // TASK_BIND program identity: words [PROGRAM_ID, TXN_ID) and hash words
  // [PACKAGE_HASH, PROGRAM_EPOCH). Checked against the generated layout below.
  localparam int unsigned BIND_ID_W = 7,
  localparam int unsigned BIND_HASH_W = 4,
  localparam int unsigned ID_W = 64
) (
  input  logic clk,
  input  logic rst_n,

  // ---- boundary links, C025 C ABI shapes. Channel 0 = CTRL, 1 = EVENT ----
  input  logic [1:0]    g2t_valid_i,
  output logic [1:0]    g2t_ready_o,
  input  logic [9:0]    g2t_words_flat_i,    // [ch*5 +: 5] words on the link, header included
  input  logic [2175:0] g2t_frame_flat_i,    // [ch*1088 +: 1088]
  output logic [1:0]    t2g_valid_o,
  input  logic [1:0]    t2g_ready_i,
  output logic [9:0]    t2g_words_flat_o,
  output logic [2175:0] t2g_frame_flat_o,

  // ---- inbound frames this endpoint does not own; the Tile top consumes ----
  output logic [1:0]    fwd_valid_o,
  input  logic [1:0]    fwd_ready_i,
  output logic [9:0]    fwd_words_flat_o,
  output logic [2175:0] fwd_frame_flat_o,

  // ---- Core / engine facts, one per Context (never tied inside) ----
  input  logic         task_ret_valid_i,      // helper TASK_RET (STOP) offered
  input  owner_t       task_ret_owner_i,      // its FULL owner
  output logic         task_ret_ready_o,      // always 1: consumed the cycle it is offered
  output logic         task_ret_reject_o,     // no started Task with this exact owner, or a duplicate
  input  logic [CONTEXT_COUNT-1:0] backend_drained_i,     // native ROB empty
  input  logic [CONTEXT_COUNT*64-1:0] backend_drained_generation_i,  // [c*64 +: 64]
  input  logic [CONTEXT_COUNT-1:0] launch_pending_i,      // helper launches still outstanding
  input  logic [CONTEXT_COUNT-1:0] w6_idle_i,             // W6 wait / region projection idle
  input  logic [CONTEXT_COUNT-1:0] w4_old_inflight_i,     // old-epoch memory work outstanding
  input  logic [CONTEXT_COUNT-1:0] region_ended_i,
  input  logic [CONTEXT_COUNT-1:0] w4_closed_i,           // real W4 closure

  // ---- PHASE_SIGNAL requests (SIGNAL_PHASE helper) ----
  input  logic [CONTEXT_COUNT-1:0]       phase_req_valid_i,
  output logic [CONTEXT_COUNT-1:0]       phase_req_ready_o,
  input  owner_t [CONTEXT_COUNT-1:0]     phase_req_owner_i,
  input  logic [CONTEXT_COUNT-1:0]       phase_req_direction_i,

  // Presentation-independent admission probe for the Core's ownerReady scheduling
  // hint: the terminal store's per-slot state, minus only the freeze. The handshake
  // itself stays valid-gated — never substitute one for the other.
  output logic [CONTEXT_COUNT-1:0]       phase_probe_o,

  // ---- Tile-top facts: residency owner, fetch gate, profile ----
  input  logic [CONTEXT_COUNT-1:0] program_ready_i,
  input  logic [CONTEXT_COUNT-1:0] fetch_gate_open_i,
  input  word_t profile_generation_i,

  // ---- reset segment owner handshakes (the Tile top connects the owners) ----
  input  logic         group_poisoned_i,
  input  word_t        reset_fault_ref_i,
  output logic         clear_ingress_valid_o,
  input  logic         clear_ingress_ready_i,
  input  logic [4:0]   drain_evidence_i,                  // C017 bits 0..4
  input  logic         post_event_clear_i,                // no unaccepted POST_EVENT
  output logic         mark_events_o,
  input  word_t        mark_count_i,
  output logic         invalidate_valid_o,
  input  logic         invalidate_ready_i,
  input  logic         refs_zero_i,
  input  logic         abandon_ready_i,
  output logic         abandon_events_o,
  output logic         rebuild_valid_o,
  input  logic         rebuild_ready_i,
  output logic         issue_frozen_o,
  output logic         reset_active_o,
  output logic         reset_done_o,
  output logic         reset_failure_o,
  output word_t        reset_ref_o,
  output logic [5:0]   is_quiescent_snapshot_o,
  output word_t        stale_cancels_o,
  output logic         cancel_fault_o,
  output logic         reset_req_reject_o,

  // ---- external fault abort (first-fault / region failure owner) ----
  input  logic         fault_abort_valid_i,
  input  owner_t       fault_abort_owner_i,
  input  task_status_t fault_abort_status_i,
  input  word_t        fault_abort_ref_i,
  output logic         fault_abort_ready_o,

  // ---- Arena invalidation master: the C029 interface in l1_bank shapes ----
  output logic [CONTEXT_COUNT-1:0]           inv_valid_o,
  input  logic [CONTEXT_COUNT-1:0]           inv_ready_i,
  output logic [CONTEXT_COUNT-1:0][BANK_IDX_W-1:0]  inv_bank_o,
  output logic [CONTEXT_COUNT-1:0][BANK_ADDR_W-1:0] inv_addr_o,
  output logic [CONTEXT_COUNT-1:0][BANK_LEN_W-1:0]  inv_len_o,
  input  logic [CONTEXT_COUNT-1:0]           inv_ack_i,
  input  logic [CONTEXT_COUNT-1:0]           inv_rej_i,
  input  logic [CONTEXT_COUNT-1:0][2:0]      inv_rej_code_i,
  output logic [CONTEXT_COUNT*64-1:0]         inv_alloc_o,   // [c*64 +: 64]
  output logic [CONTEXT_COUNT*64-1:0]         inv_gen_o,     // [c*64 +: 64]

  // ---- Frame placement of the real ledger, per Context c (bank b at (c*BANKS+b)) ----
  output logic [CONTEXT_COUNT-1:0]               place_valid_o,
  output logic [CONTEXT_COUNT*64-1:0]         place_ctx_generation_o,   // [c*64 +: 64]
  output logic [CONTEXT_COUNT*64-1:0]         place_arena_generation_o, // [c*64 +: 64]
  output logic [CONTEXT_COUNT*BANKS*BYTE_AW-1:0] place_bank_base_o,
  output logic [CONTEXT_COUNT*BANKS*BYTE_AW-1:0] place_bank_bytes_o,
  output logic [CONTEXT_COUNT*64-1:0]         place_reserved_bytes_o,   // [c*64 +: 64]
  output logic [CONTEXT_COUNT*64-1:0]         place_stripe_bytes_o,     // [c*64 +: 64]
  output logic [CONTEXT_COUNT*2-1:0]          ctx_ledger_state_o,       // [c*2 +: 2] ledger Context state
  output logic [CONTEXT_COUNT*4-1:0]          ctx_frame_state_o,        // [c*4 +: 4] slot_frame state_o

  // ---- launch tables: per Context c, record k at ((c*DESC_SLOTS)+k)*DESC_W ----
  output logic [CONTEXT_COUNT-1:0]               launch_closed_o,
  output logic [CONTEXT_COUNT*DESC_SLOTS*DESC_W-1:0] launch_desc_flat_o,
  output logic [CONTEXT_COUNT*64-1:0]         launch_count_o,           // [c*64 +: 64] stored records
  output logic [CONTEXT_COUNT*BIND_ID_W*64-1:0] launch_program_flat_o,  // [(c*BIND_ID_W + w)*64 +: 64]

  // ---- Core-facing Context state ----
  output logic [CONTEXT_COUNT-1:0] ctx_final_committed_o,
  output logic [CONTEXT_COUNT-1:0] ctx_accepted_o,
  output logic [CONTEXT_COUNT-1:0] ctx_executable_o,
  output logic [CONTEXT_COUNT-1:0] ctx_cancelled_o,
`ifdef CN_CU_EXEC_N1
  input logic cu_exec_session_i,
  // Additional owner evidence at DRAIN, not an alternative STOP source.
  input  logic [CONTEXT_COUNT-1:0] cu_finish_ok_i,
  output logic [CONTEXT_COUNT-1:0] cu_old_terminal_o,
  // Native P0 reads the real pre-FINAL ticket, never infers authorization from an enqueued BIND.
  output logic [CONTEXT_COUNT-1:0] cu_final_valid_o,
  output logic [CONTEXT_COUNT*7*64-1:0] cu_final_key_o,
`endif
`ifdef CN_CU_V4_EXEC
  // V4-15 functional MATRIX_LAST_USE receipt channel (Tile -> Group C-ABI, P1 valid&&ready).
  input  logic [CONTEXT_COUNT-1:0]       cu_v4_lu_fire_i,
  input  logic [CONTEXT_COUNT-1:0][63:0] cu_v4_lu_phase_gen_i,
  input  logic [CONTEXT_COUNT-1:0][1:0]  cu_v4_lu_pairs_i,
  output logic                           cu_v4_lu_valid_o,
  input  logic                           cu_v4_lu_ready_i,
  output word_t                          cu_v4_lu_schema_ver_o,
  output word_t                          cu_v4_lu_launch_gen_o,
  output word_t                          cu_v4_lu_root_launch_gen_o,
  output word_t                          cu_v4_lu_dispatch_ord_o,
  output word_t                          cu_v4_lu_task_id_o,
  output word_t                          cu_v4_lu_ctx_handle_o,
  output word_t                          cu_v4_lu_tile_id_o,
  output word_t                          cu_v4_lu_ctx_slot_o,
  output word_t                          cu_v4_lu_ctx_gen_o,
  output word_t                          cu_v4_lu_prog_epoch_o,
  output word_t                          cu_v4_lu_frame_gen_o,
  output word_t                          cu_v4_lu_phase_gen_o,
  output word_t                          cu_v4_lu_ticket_key_o,
  output word_t                          cu_v4_lu_release_seq_o,
  output word_t                          cu_v4_lu_granted_pairs_o,
  output word_t                          cu_v4_lu_released_pairs_o,
  output word_t                          cu_v4_lu_released_terms_o,
  // V4-16: exact 1-cycle RESUME_DONE ACK fire edge and stale RETIRE counter.
  output logic                           reset_resume_fire_o,
  output word_t                          cu_v4_stale_retires_o,
`endif
  output owner_t [CONTEXT_COUNT-1:0] ctx_owner_o,

  // ---- physical retirement fact (C041): the matched local RETIRE ----
  // One-cycle pulse, registered on the edge that consumed a RETIRE honored
  // for the EXACT Task: tile, slot, Context generation and the Arena
  // generation of a RUNNING Task whose RETIRE_READY already fired, i.e.
  // after its drain (the RETIRE_READY implied no pending launch). It is the
  // only per-Task release trigger of Tile-local owner state (the mfe_top
  // binding entries); a stale or unmatched RETIRE, a replayed RETIRE, a
  // rollback, a compensation and rst_n never produce it. The three owner
  // words are that Task's exact generations and are valid with the pulse.
  output logic         ctx_retired_o,
  output word_t        ctx_retired_slot_o,
  output word_t        ctx_retired_generation_o,
  output word_t        ctx_retired_arena_o,

  // ---- observability ----
  output logic [TICKET_ENTRIES-1:0] ticket_live_o,
  output word_t pool_version_o,
  output logic proto_error_o,        // sticky endpoint protocol error
  output logic [TIX_W-1:0] proto_error_tix_o,  // ticket a protocol error is attributed to
  output logic silent_drop_o,        // sticky: an owned frame was malformed and dropped
  output logic owner_error_o,        // a real owner raised its own invariant
  output logic ledger_busy_o,
  output logic report_fire_o,        // one cycle after a RESOURCE_UPDATE fired
  output logic [2:0] report_kind_o,  // report_kind_t
  output word_t report_version_o,
  output word_t report_arena_o,
  // receipt riding the frame currently offered on each link (never wire data)
  output logic [2:0] t2g_ctrl_kind_o,   // frame_kind_t
  output logic [2:0] t2g_evt_kind_o,    // frame_kind_t
  output logic [2:0] t2g_evt_rpt_o      // report_kind_t of an offered RESOURCE_UPDATE
);
  localparam int unsigned FRAME_W = 1088;

  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

`ifdef CN_CU_V4_EXEC
  localparam int unsigned BIND_EPOCH_IDX = CN_OFF_TASK_BIND_PROGRAM_EPOCH - CN_OFF_TASK_BIND_PROGRAM_ID;
`endif

  initial begin
    assert (CONTEXT_COUNT == c029_params_pkg::C1_CONTEXTS ||
            CONTEXT_COUNT == c029_params_pkg::C2_CONTEXTS)
      else $fatal(1, "C040A_ASSERT endpoint Context count is not a sourced target");
    assert (BIND_ID_W == CN_OFF_TASK_BIND_TXN_ID - CN_OFF_TASK_BIND_PROGRAM_ID &&
            BIND_HASH_W == CN_OFF_TASK_BIND_PROGRAM_EPOCH - CN_OFF_TASK_BIND_PACKAGE_HASH)
      else $fatal(1, "C040A_ASSERT endpoint TASK_BIND geometry left the generated layout");
`ifdef CN_CU_V4_EXEC
    assert (BIND_EPOCH_IDX == 6 && BIND_EPOCH_IDX < BIND_ID_W)
      else $fatal(1, "C040A_ASSERT V4 BIND_EPOCH_IDX mismatch");
`endif
    assert (TICKET_ENTRIES >= CONTEXT_COUNT && TICKET_ENTRIES <= 64 &&
`ifdef CN_CU_EXEC_N1
            DESC_SLOTS >= 1 && DESC_SLOTS <= 32)
`else
            DESC_SLOTS >= 1 && DESC_SLOTS <= SLOTS)
`endif
      else $fatal(1, "C040A_ASSERT endpoint table bounds");
  end

  // ------------------------------------------------------------------
  // state
  // ------------------------------------------------------------------
  logic st_valid [1:0];
  logic [4:0] st_words [1:0];
  logic [FRAME_W-1:0] st_frame [1:0];
  logic [FRAME_W-1:0] g2t_frame [1:0];
  logic st_release [1:0];

  ticket_state_t tk_state [TICKET_ENTRIES];
  word_t tk_launch [TICKET_ENTRIES];
  word_t tk_root [TICKET_ENTRIES];
  word_t tk_dispatch [TICKET_ENTRIES];
  word_t tk_task [TICKET_ENTRIES];
  word_t tk_handle [TICKET_ENTRIES];
  word_t tk_plan_txn [TICKET_ENTRIES];
  word_t tk_hold_txn [TICKET_ENTRIES];
  word_t tk_final_txn [TICKET_ENTRIES];
  word_t tk_gen [TICKET_ENTRIES];
  word_t tk_pool_ver [TICKET_ENTRIES];
  word_t tk_profile_gen [TICKET_ENTRIES];
  word_t tk_reserved [TICKET_ENTRIES];
  word_t tk_stripe [TICKET_ENTRIES];
  word_t tk_arena [TICKET_ENTRIES];
  word_t tk_bind_count [TICKET_ENTRIES];
  logic [3:0] tk_req [TICKET_ENTRIES];
  logic [CTX_AW-1:0] tk_slot [TICKET_ENTRIES];
  logic tk_version_stale [TICKET_ENTRIES];
  logic tk_rollback_req [TICKET_ENTRIES];
  logic tk_roll_fault_owed [TICKET_ENTRIES];
  logic tk_cancel [TICKET_ENTRIES];
  logic tk_abort_sent [TICKET_ENTRIES];
  logic tk_start_owed [TICKET_ENTRIES];
  logic [TICKET_ENTRIES-1:0] authorized_start;
  logic tk_ret_intent [TICKET_ENTRIES];
  logic tk_drain_issued [TICKET_ENTRIES];
  logic tk_finish_issued [TICKET_ENTRIES];
  logic tk_retire_auth [TICKET_ENTRIES];
  logic tk_ts_retired [TICKET_ENTRIES];
  logic tk_reclaimed [TICKET_ENTRIES];
  logic tk_final_faulted [TICKET_ENTRIES];
`ifdef CN_CU_V4_EXEC
  logic  tk_final_rpt_fired [TICKET_ENTRIES];
  logic  tk_lu_pending      [TICKET_ENTRIES];
  logic  tk_lu_sent         [TICKET_ENTRIES];
  word_t tk_lu_phase_gen    [TICKET_ENTRIES];
  word_t tk_lu_release_seq  [TICKET_ENTRIES];
  logic [1:0] tk_lu_pairs   [TICKET_ENTRIES];
  logic  lu_head_valid_q;
  logic [TIX_W-1:0] lu_head_tix_q;
  word_t lu_seq_ctr_q;
  word_t v4_stale_retires_q;
  logic  v4_le_msg_valid, v4_le_is_retire, v4_le_root_eq_launch;
  logic  v4_le_ticket_found, v4_le_slot_eq, v4_le_ctx_gen_eq;
  logic  v4_le_state_auth, v4_le_state_live, v4_le_retire_meta_ok;
  logic  v4_le_cancel_latch, v4_le_cancel_live_ep, v4_le_cancel_stale_ep;
  logic  v4_le_retire_allow, v4_le_retire_drop, v4_le_no_live_effect;
  owner_t v4_wire_cancel_owner;
`endif

  launch_desc_t ld_rec [CONTEXT_COUNT][DESC_SLOTS];
  logic [DESC_AW:0] ld_count [CONTEXT_COUNT];
  logic ld_bind_err [CONTEXT_COUNT];
  logic ld_closed [CONTEXT_COUNT];
  word_t ld_prog [CONTEXT_COUNT][BIND_ID_W];
  word_t slot_arena [CONTEXT_COUNT];
  word_t pool_version;
  word_t drain_seq;

  // T2G path
  logic ctrl_push_valid, ctrl_push_ready, ctrl_out_valid, ctrl_out_fire;
  logic evt_push_valid, evt_push_ready, evt_out_valid, evt_out_fire;
  t2g_entry_t ctrl_push_data, ctrl_out_data, evt_push_data, evt_out_data;
  logic ctrl_fifo_empty, evt_fifo_empty;
  logic hold_ctrl_valid, hold_evt_valid, own_ctrl_push, own_evt_push;
  t2g_entry_t hold_ctrl, hold_evt, term_entry, phase_entry, ack_entry;
  logic term_msg_fire, phase_fire, ack_fire;
  logic phase_link_pending, terminal_link_pending, reset_link_pending;
  logic report_fire_q;
  logic [2:0] report_kind_q;
  word_t report_version_q, report_arena_q;

  // dispatch (at most one inbound owned frame consumed per cycle)
  word_t st_m, st_pw;
  logic st_full, st_is_owned, st_req_legal, st_run_legal;
  logic dsp_allowed, dsp_apply, dsp_silent, dsp_fire, dsp_ctrl_push;
  logic dsp_ctrl_rsp, dsp_evt_rsp, dsp_new, dsp_hold, dsp_state_wr, dsp_req_wr;
  logic dsp_version_stale, dsp_rollback, dsp_cancel, dsp_retire_auth, dsp_final;
  logic dsp_desc_wr, dsp_bind_err, dsp_bind_close;
  ticket_state_t dsp_state;
  logic [3:0] dsp_req;
  int dsp_t;
  logic [CTX_AW-1:0] dsp_slot;
  logic [DESC_AW-1:0] dsp_desc_idx;
  launch_desc_t dsp_desc;
  word_t dsp_bind_count;
  word_t dsp_bind_prog [BIND_ID_W];
  t2g_entry_t dsp_ctrl_entry, dsp_evt_entry;
  logic dsp_run_begin, dsp_reset_req, dsp_cancel_port;
  owner_t dsp_cancel_owner;
  logic endpoint_quiet;

  // ledger client
  typedef enum logic [1:0] { LC_IDLE, LC_CMD, LC_REC, LC_WAIT } lc_state_t;
  lc_state_t lc_state;
  logic [TIX_W-1:0] lc_tix;
  logic [3:0] lc_op;
  int unsigned lc_rec_idx;
  int unsigned lc_rec_count;
  logic reply_wants_evt, reply_fire;

  // terminal store commands / phase ingress
  logic ts_cmd_valid, ts_cmd_ready, ts_cmd_reject, ts_msg_valid, ts_msg_ready;
  terminal_msg_t ts_msg;
  logic ts_phase_valid, ts_phase_ready, ts_phase_in_valid, ts_phase_in_ready;
  phase_msg_t ts_phase;
  owner_t ts_phase_in_owner;
  logic ts_phase_in_direction;
  logic [CONTEXT_COUNT-1:0] ts_active, ts_retire_sent, ts_completion_pending, ts_aborted;
  logic [CONTEXT_COUNT-1:0] ts_phase_pending;
  logic [CONTEXT_COUNT-1:0] ts_phase_probe;
  owner_t [CONTEXT_COUNT-1:0] ts_live_owner;
  cmd_kind_t cmd_kind;
  logic [TIX_W-1:0] cmd_tix;
  logic cmd_valid;
  owner_t cmd_owner;
  logic cmd_exec_drained, cmd_no_old_inflight, cmd_region_ended, cmd_local_reclaimed, cmd_w4_closed;
  task_status_t cmd_finish_status;
  word_t cmd_drain_seq, cmd_fault_ref;
  logic [CTX_AW-1:0] ph_ptr, ph_sel;
  logic ph_pick;
  logic ret_match;
  logic [TIX_W-1:0] ret_tix;
  logic [TIX_W-1:0] proto_error_tix;

  // abort writer mux (reset endpoint > held external fault > endpoint's own)
  logic own_abort_valid, own_abort_present;
  logic [TIX_W-1:0] own_abort_tix;
  owner_t own_abort_owner, ts_abort_owner;
  task_status_t own_abort_status, ts_abort_status;
  word_t own_abort_ref, ts_abort_ref;
  logic ext_p_valid, ext_present;
  owner_t ext_p_owner;
  task_status_t ext_p_status;
  word_t ext_p_ref;
  logic ts_abort_valid;

  // reset endpoint wires
  logic ep_run_ready, ep_req_ready, ep_req_reject, ep_ack_valid, ep_ack_ready;
  reset_phase_t ep_req_phase, ep_ack_phase;
  word_t ep_ack_generation, ep_ack_marked;
  logic [5:0] ep_ack_mask;
  logic ep_issue_frozen, ep_reset_active, ep_reset_done, ep_reset_failure;
  word_t ep_reset_ref;
  logic ep_abort_valid, ep_mark_events, ep_invalidate_valid, ep_abandon_events;
  logic ep_rebuild_valid, ep_cancel_ready, ep_cancel_fault;
  owner_t ep_abort_owner;
  task_status_t ep_abort_status;
  word_t ep_abort_ref;
  logic [5:0] ep_drain_evidence;

  // ledger wires
  logic lg_cmd_valid, lg_cmd_ready, lg_rec_valid, lg_rec_ready, lg_rsp_valid, lg_rsp_ready;
  logic [3:0] lg_cmd_op;
  logic [CTX_AW-1:0] lg_cmd_ctx, lg_rsp_ctx;
  word_t lg_cmd_ctx_generation, lg_cmd_ticket, lg_cmd_profile_generation, lg_cmd_owner;
  word_t lg_cmd_view_alloc_id, lg_cmd_arena_alloc_gen;
  logic [ADDR_AW-1:0] lg_cmd_reserved_bytes, lg_cmd_logical, lg_cmd_arena_offset, lg_cmd_base_addr;
  logic [BYTE_AW-1:0] lg_cmd_alignment, lg_cmd_stripe, lg_rec_size;
  logic [BANK_AW:0] lg_cmd_seg_count, lg_rec_bank;
  logic [63:0] lg_cmd_layout_count;
  logic [SLOTS-1:0] lg_cmd_slot_mask;
  logic [SLOT_AW:0] lg_cmd_slot, lg_rec_slot;
  logic [ADDR_AW-1:0] lg_rec_arena_offset, lg_rec_logical;
  logic [6:0] lg_rsp_code;
  word_t lg_rsp_arena_gen, lg_rsp_view_alloc_id, lg_dbg_arena_gen;
  logic [CONTEXT_COUNT-1:0] lg_exec_drained, lg_retire_ready;
  logic [CONTEXT_COUNT-1:0] lg_inv_valid, lg_inv_rej;
  logic [CONTEXT_COUNT*(BANK_AW+1)-1:0] lg_inv_bank;
  logic [CONTEXT_COUNT*BYTE_AW-1:0] lg_inv_addr, lg_inv_len;
  logic [CONTEXT_COUNT*ID_W-1:0] lg_inv_alloc, lg_inv_gen;
  logic [CONTEXT_COUNT*4-1:0] lg_dbg_ctx_state, lg_dbg_frame_state;
  logic [CONTEXT_COUNT*BANKS*BYTE_AW-1:0] lg_dbg_cres_start, lg_dbg_cres_size;
  logic lg_dbg_invariant_error;

  logic proto_error, silent_drop;

  // ------------------------------------------------------------------
  // helpers
  // ------------------------------------------------------------------
  function automatic word_t fw(input logic [FRAME_W-1:0] f, input int unsigned idx);
    return f[idx*64 +: 64];
  endfunction
  function automatic logic [FRAME_W-1:0] sw(input logic [FRAME_W-1:0] f, input int unsigned idx, input word_t v);
    logic [FRAME_W-1:0] r;
    r = f;
    r[idx*64 +: 64] = v;
    return r;
  endfunction
  // Payload word `off` of the CTRL inbound stage.
  function automatic word_t stage_word(input int unsigned off);
    return fw(st_frame[0], CN_HEADER_WORDS + off);
  endfunction
  // True when the link really carried payload word `off` of the staged frame.
  function automatic logic on_link(input int unsigned off);
    return {27'b0, st_words[0]} >= 32'(CN_HEADER_WORDS + off + 1);
  endfunction
  function automatic logic is_owned(input word_t m);
    return m == 64'(CN_MSG_TASK_PLAN) || m == 64'(CN_MSG_TASK_COMMIT) ||
           m == 64'(CN_MSG_TASK_BIND_DESC) || m == 64'(CN_MSG_TASK_BIND) ||
           m == 64'(CN_MSG_TASK_COMMIT_FINAL) || m == 64'(CN_MSG_TICKET_ROLLBACK) ||
           m == 64'(CN_MSG_CANCEL_TASK) || m == 64'(CN_MSG_RETIRE) ||
           m == 64'(CN_MSG_RUN_BEGIN) || m == 64'(CN_MSG_RESET_PHASE_REQ);
  endfunction
  function automatic logic needs_ctrl_rsp(input word_t m);
    return m == 64'(CN_MSG_TASK_PLAN) || m == 64'(CN_MSG_TASK_COMMIT) ||
           m == 64'(CN_MSG_TASK_BIND) || m == 64'(CN_MSG_TASK_COMMIT_FINAL) ||
           m == 64'(CN_MSG_TICKET_ROLLBACK);
  endfunction
  function automatic int find_ticket(input word_t lg, input word_t rt, input word_t dp,
                                     input word_t tk, input word_t hd);
    find_ticket = -1;
    for (int i = 0; i < TICKET_ENTRIES; i++)
      if (tk_state[i] != T_FREE && tk_launch[i] == lg && tk_root[i] == rt &&
          tk_dispatch[i] == dp && tk_task[i] == tk && tk_handle[i] == hd)
        find_ticket = i;
  endfunction
  // The one live ticket whose reservation (txn, slot, generation) is this.
  function automatic int find_held(input word_t txn, input word_t slot, input word_t gen);
    find_held = -1;
    for (int i = 0; i < TICKET_ENTRIES; i++)
      if ((tk_state[i] == T_HELD || tk_state[i] == T_PREPARING || tk_state[i] == T_BOUND) &&
          tk_hold_txn[i] == txn && 64'(tk_slot[i]) == slot && tk_gen[i] == gen)
        find_held = i;
  endfunction
  function automatic int free_ticket();
    free_ticket = -1;
    for (int i = 0; i < TICKET_ENTRIES; i++)
      if (free_ticket < 0 && tk_state[i] == T_FREE) free_ticket = i;
  endfunction
  // The live ticket that owns Context slot s (from its HOLD to its completion).
  function automatic int ticket_in_slot(input int s);
    ticket_in_slot = -1;
    for (int i = 0; i < TICKET_ENTRIES; i++)
      if (tk_state[i] != T_FREE && tk_state[i] != T_PLANNED &&
`ifdef CN_CU_EXEC_N1
          // A competing HOLD is not an owner. In particular it must not
          // steal a stalled terminal's slot or its COMPLETION_ACK ticket.
          (!cu_exec_session_i || tk_state[i] != T_HOLDING) &&
`endif
          int'(tk_slot[i]) == s)
        ticket_in_slot = i;
  endfunction
  function automatic owner_t ticket_owner(input int t);
    owner_t o;
    o.ctx = '{tile_id: TILE_ID, ctx_slot: 64'(tk_slot[t]), ctx_generation: tk_gen[t]};
    o.task_key = '{launch_generation: tk_launch[t], root_launch_generation: tk_root[t],
                   dispatch_ordinal: tk_dispatch[t], task_id: tk_task[t],
                   context_handle: tk_handle[t]};
    return o;
  endfunction
  // The compiler hold layout expressed by TASK_COMMIT: a stripe that fits the
  // ledger's byte field and a reservation that splits exactly into BANK_COUNT
  // uniform per-bank records inside the ledger's address field. The ledger
  // stays the authority on placement, capacity and stripe multiples.
  function automatic logic layout_ok(input word_t reserved, input word_t stripe);
    return (stripe != 64'd0) && (stripe < 64'(1 << BYTE_AW)) &&
           ((reserved % 64'(BANKS)) == 64'd0) && (reserved < 64'(1 << ADDR_AW));
  endfunction
  function automatic logic [BYTE_AW-1:0] per_bank(input word_t reserved);
    return BYTE_AW'(reserved / 64'(BANKS));
  endfunction
  function automatic word_t hold_outcome(input logic [6:0] code);
    case (code)
      L_WAIT_CAPACITY, L_WAIT_FRAGMENTATION, L_BAD_STATE: hold_outcome = OUT_WAIT;
      L_STALE: hold_outcome = OUT_STALE;
      default: hold_outcome = OUT_FAULT;
    endcase
  endfunction
  function automatic word_t hold_reason(input logic [6:0] code);
    case (code)
      L_WAIT_CAPACITY: hold_reason = WHY_CAPACITY;
      L_WAIT_FRAGMENTATION: hold_reason = WHY_FRAGMENTATION;
      L_BAD_STATE: hold_reason = WHY_SLOT;
      default: hold_reason = 64'd0;
    endcase
  endfunction
  // Every terminal DRAIN condition: distinct owner facts plus the terminal
  // store's own "a phase byte is still owed" (a same-edge phase accept of this
  // slot is the other half of that rule).
  function automatic logic drain_ready(input int t);
    int c;
    c = int'(tk_slot[t]);
    return (tk_ret_intent[t] || tk_cancel[t] || ts_aborted[c]) && backend_drained_i[c] &&
           (backend_drained_generation_i[c*64 +: 64] == tk_gen[t]) &&
`ifdef CN_CU_EXEC_N1
           // Capture closure while the RUNNING owner still supplies it.
           // A pre-START cancel must reach the store's abort writer before
           // RETIRE can withdraw that writer's ticket.
           (!cu_exec_session_i || (cu_finish_ok_i[c] && (!tk_cancel[t] || ts_aborted[c]))) &&
`endif
           !launch_pending_i[c] && w6_idle_i[c] && !w4_old_inflight_i[c] && region_ended_i[c] &&
           !ts_phase_pending[c] && !(ts_phase_in_valid && (int'(ph_sel) == c) && ts_phase_in_ready);
  endfunction
  function automatic t2g_entry_t mk_ack(input word_t txn, input int unsigned ack_for,
                                        input word_t outcome, input word_t reason);
    logic [FRAME_W-1:0] f;
    f = '0;
    f = sw(f, 0, 64'(CN_MSG_ACK));
    f = sw(f, 1, 64'(CN_WORDS_ACK));
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_TXN_ID, txn);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_ACK_FOR_MESSAGE_TYPE, 64'(ack_for));
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_OP_SEQ, 64'd0);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_OUTCOME, outcome);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_WAIT_REASON, outcome == OUT_WAIT ? reason + 64'd1 : 64'd0);
    return '{frame: f, words: 5'(CN_HEADER_WORDS + CN_WORDS_ACK), tix: '0, kind: K_NONE, rpt: RPT_NONE};
  endfunction
  // The FINAL ACCEPTED ACK is the only frame whose fire has a side effect.
  function automatic t2g_entry_t mk_final_accept(input word_t txn, input logic [TIX_W-1:0] tix);
    logic [FRAME_W-1:0] f;
    f = '0;
    f = sw(f, 0, 64'(CN_MSG_ACK));
    f = sw(f, 1, 64'(CN_WORDS_ACK));
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_TXN_ID, txn);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_ACK_FOR_MESSAGE_TYPE, 64'(CN_MSG_TASK_COMMIT_FINAL));
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_OP_SEQ, 64'd0);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_OUTCOME, OUT_ACCEPTED);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_ACK_WAIT_REASON, 64'd0);
    return '{frame: f, words: 5'(CN_HEADER_WORDS + CN_WORDS_ACK), tix: tix,
             kind: K_FINAL_ACCEPT, rpt: RPT_NONE};
  endfunction
  function automatic t2g_entry_t mk_report(input word_t slot, input word_t gen,
                                           input word_t version, input word_t arena,
                                           input logic [2:0] kind);
    logic [FRAME_W-1:0] f;
    f = '0;
    f = sw(f, 0, 64'(CN_MSG_RESOURCE_UPDATE));
    f = sw(f, 1, 64'(CN_WORDS_RESOURCE_UPDATE));
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RESOURCE_UPDATE_TILE_ID, TILE_ID);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RESOURCE_UPDATE_CTX_SLOT, slot);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RESOURCE_UPDATE_CTX_GENERATION, gen);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RESOURCE_UPDATE_VERSION, version);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RESOURCE_UPDATE_ARENA_ALLOC_GEN, arena);
    return '{frame: f, words: 5'(CN_HEADER_WORDS + CN_WORDS_RESOURCE_UPDATE), tix: '0,
             kind: K_REPORT, rpt: kind};
  endfunction
  function automatic t2g_entry_t mk_terminal(input terminal_msg_t m, input logic [TIX_W-1:0] tix);
    logic [FRAME_W-1:0] f;
    f = '0;
    if (m.is_completion) begin
      f = sw(f, 0, 64'(CN_MSG_TASK_COMPLETION));
      f = sw(f, 1, 64'(CN_WORDS_TASK_COMPLETION));
      f = sw(f, CN_HEADER_WORDS + CN_OFF_TASK_COMPLETION_LAUNCH_GENERATION, m.owner.task_key.launch_generation);
      f = sw(f, CN_HEADER_WORDS + CN_OFF_TASK_COMPLETION_ROOT_LAUNCH_GENERATION, m.owner.task_key.root_launch_generation);
      f = sw(f, CN_HEADER_WORDS + CN_OFF_TASK_COMPLETION_DISPATCH_ORDINAL, m.owner.task_key.dispatch_ordinal);
      f = sw(f, CN_HEADER_WORDS + CN_OFF_TASK_COMPLETION_TASK_ID, m.owner.task_key.task_id);
      f = sw(f, CN_HEADER_WORDS + CN_OFF_TASK_COMPLETION_CONTEXT_HANDLE, m.owner.task_key.context_handle);
      f = sw(f, CN_HEADER_WORDS + CN_OFF_TASK_COMPLETION_STATUS, 64'(m.status));
      f = sw(f, CN_HEADER_WORDS + CN_OFF_TASK_COMPLETION_FIRST_FAULT_REF, m.first_fault_ref);
      return '{frame: f, words: 5'(CN_HEADER_WORDS + CN_WORDS_TASK_COMPLETION), tix: tix,
               kind: K_COMPLETION, rpt: RPT_NONE};
    end
    f = sw(f, 0, 64'(CN_MSG_RETIRE_READY));
    f = sw(f, 1, 64'(CN_WORDS_RETIRE_READY));
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RETIRE_READY_LAUNCH_GENERATION, m.owner.task_key.launch_generation);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RETIRE_READY_ROOT_LAUNCH_GENERATION, m.owner.task_key.root_launch_generation);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RETIRE_READY_DISPATCH_ORDINAL, m.owner.task_key.dispatch_ordinal);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RETIRE_READY_TASK_ID, m.owner.task_key.task_id);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RETIRE_READY_CONTEXT_HANDLE, m.owner.task_key.context_handle);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RETIRE_READY_CTX_SLOT, m.owner.ctx.ctx_slot);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RETIRE_READY_CTX_GENERATION, m.owner.ctx.ctx_generation);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RETIRE_READY_DRAIN_EVIDENCE_SEQ, m.drain_evidence_seq);
    return '{frame: f, words: 5'(CN_HEADER_WORDS + CN_WORDS_RETIRE_READY), tix: tix,
             kind: K_RETIRE_READY, rpt: RPT_NONE};
  endfunction
  function automatic t2g_entry_t mk_phase(input phase_msg_t p);
    logic [FRAME_W-1:0] f;
    f = '0;
    f = sw(f, 0, 64'(CN_MSG_PHASE_SIGNAL));
    f = sw(f, 1, 64'(CN_WORDS_PHASE_SIGNAL));
    f = sw(f, CN_HEADER_WORDS + CN_OFF_PHASE_SIGNAL_LAUNCH_GENERATION, p.task_key.launch_generation);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_PHASE_SIGNAL_ROOT_LAUNCH_GENERATION, p.task_key.root_launch_generation);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_PHASE_SIGNAL_DISPATCH_ORDINAL, p.task_key.dispatch_ordinal);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_PHASE_SIGNAL_TASK_ID, p.task_key.task_id);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_PHASE_SIGNAL_CONTEXT_HANDLE, p.task_key.context_handle);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_PHASE_SIGNAL_DIRECTION, 64'(p.direction));
    return '{frame: f, words: 5'(CN_HEADER_WORDS + CN_WORDS_PHASE_SIGNAL), tix: '0,
             kind: K_PHASE, rpt: RPT_NONE};
  endfunction
  function automatic t2g_entry_t mk_reset_ack(input reset_phase_t phase, input word_t generation,
                                              input word_t marked, input logic [5:0] mask);
    logic [FRAME_W-1:0] f;
    f = '0;
    f = sw(f, 0, 64'(CN_MSG_RESET_PHASE_ACK));
    f = sw(f, 1, 64'(CN_WORDS_RESET_PHASE_ACK));
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RESET_PHASE_ACK_PHASE, 64'(phase));
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RESET_PHASE_ACK_RUN_GENERATION, generation);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RESET_PHASE_ACK_PENDING_TO_RESET, marked);
    f = sw(f, CN_HEADER_WORDS + CN_OFF_RESET_PHASE_ACK_EVIDENCE_MASK, 64'(mask));
    return '{frame: f, words: 5'(CN_HEADER_WORDS + CN_WORDS_RESET_PHASE_ACK), tix: '0,
             kind: K_RESET_ACK, rpt: RPT_NONE};
  endfunction

  // ------------------------------------------------------------------
  // inbound stage: one complete frame per channel, captured on its link fire
  // ------------------------------------------------------------------
  for (genvar ch = 0; ch < 2; ch++) begin : link_unpack
    assign g2t_frame[ch] = g2t_frame_flat_i[ch*FRAME_W +: FRAME_W];
    assign g2t_ready_o[ch] = rst_n && (!st_valid[ch] || st_release[ch]);
  end
  assign fwd_valid_o[0] = st_valid[0] && !st_is_owned;
  assign fwd_valid_o[1] = st_valid[1];
  assign fwd_words_flat_o = {st_words[1], st_words[0]};
  assign fwd_frame_flat_o = {st_frame[1], st_frame[0]};

  always_comb begin : decode
    int unsigned pw;
    st_m = fw(st_frame[0], 0);
    st_pw = fw(st_frame[0], 1);
    pw = cn_msg_words(int'(st_m));
    // The header's payload_words and the word count that was really on the
    // link must both equal the generated layout: a short frame is never a
    // smaller message.
    st_full = (st_m < 64'(CN_MSG_COUNT)) && (st_pw == 64'(pw)) &&
              ({27'b0, st_words[0]} == 32'(CN_HEADER_WORDS + pw));
    st_is_owned = st_valid[0] && is_owned(st_m);
    // Legality of the two epoch-owner frames, a plain function of the stage.
    st_req_legal = st_full && (st_m == 64'(CN_MSG_RESET_PHASE_REQ)) &&
                   (fw(st_frame[0], CN_HEADER_WORDS + CN_OFF_RESET_PHASE_REQ_PHASE) <= 64'd6);
    st_run_legal = st_full && (st_m == 64'(CN_MSG_RUN_BEGIN));
  end

  // ------------------------------------------------------------------
  // T2G path. One push per channel per cycle: the endpoint's own reply first,
  // then the terminal record / phase byte, then the reset ACK. Each lower
  // source holds its offer until it is served.
  // ------------------------------------------------------------------
  assign t2g_valid_o = {evt_out_valid, ctrl_out_valid};
  assign t2g_words_flat_o = {evt_out_data.words, ctrl_out_data.words};
  assign t2g_frame_flat_o = {evt_out_data.frame, ctrl_out_data.frame};
  assign ctrl_out_fire = ctrl_out_valid && t2g_ready_i[0];
  assign evt_out_fire = evt_out_valid && t2g_ready_i[1];
  assign own_ctrl_push = hold_ctrl_valid && ctrl_push_ready;
  assign own_evt_push = hold_evt_valid && evt_push_ready;
  // Buffer each owner's offer once, but acknowledge its ownership only at
  // the external wire fire. Enqueue is not RETIRE_READY, phase completion,
  // or reset-phase acknowledgement.
  assign ts_msg_ready = ctrl_out_fire &&
    (ctrl_out_data.kind == K_RETIRE_READY || ctrl_out_data.kind == K_COMPLETION);
  assign term_msg_fire = ts_msg_valid && !terminal_link_pending && ctrl_push_ready && !own_ctrl_push;
  assign ts_phase_ready = evt_out_fire && evt_out_data.kind == K_PHASE;
  assign phase_fire = ts_phase_valid && !phase_link_pending && evt_push_ready && !own_evt_push;
  assign ep_ack_ready = ctrl_out_fire && ctrl_out_data.kind == K_RESET_ACK;
  assign ack_fire = ep_ack_valid && !reset_link_pending && ctrl_push_ready &&
                    !own_ctrl_push && !term_msg_fire;
  assign ctrl_push_valid = own_ctrl_push || term_msg_fire || ack_fire;
  assign ctrl_push_data = own_ctrl_push ? hold_ctrl : term_msg_fire ? term_entry : ack_entry;
  assign evt_push_valid = own_evt_push || phase_fire;
  assign evt_push_data = own_evt_push ? hold_evt : phase_entry;
  always_comb begin : t2g_from_owners
    int t;
    t = ticket_in_slot(int'(ts_msg.owner.ctx.ctx_slot));
    term_entry = mk_terminal(ts_msg, (t >= 0) ? TIX_W'(t) : '0);
    phase_entry = mk_phase(ts_phase);
    ack_entry = mk_reset_ack(ep_ack_phase, ep_ack_generation, ep_ack_marked, ep_ack_mask);
  end

  cn_t2g_fifo #(.DEPTH(CTRL_FIFO_DEPTH)) ctrl_fifo (
    .clk(clk), .rst_n(rst_n),
    .push_valid_i(ctrl_push_valid), .push_ready_o(ctrl_push_ready), .push_data_i(ctrl_push_data),
    .out_valid_o(ctrl_out_valid), .out_data_o(ctrl_out_data), .out_ready_i(t2g_ready_i[0]),
    .seq_o(), .count_o(), .empty_o(ctrl_fifo_empty)
  );
  cn_t2g_fifo #(.DEPTH(EVENT_FIFO_DEPTH)) evt_fifo (
    .clk(clk), .rst_n(rst_n),
    .push_valid_i(evt_push_valid), .push_ready_o(evt_push_ready), .push_data_i(evt_push_data),
    .out_valid_o(evt_out_valid), .out_data_o(evt_out_data), .out_ready_i(t2g_ready_i[1]),
    .seq_o(), .count_o(), .empty_o(evt_fifo_empty)
  );

  always_comb begin : ticket_view
    for (int i = 0; i < TICKET_ENTRIES; i++) ticket_live_o[i] = (tk_state[i] != T_FREE);
  end
  // A new run epoch is admitted only with every ticket closed and no EVENT
  // byte still owed (a withdrawn hold can still owe a RESOURCE_UPDATE).
  assign endpoint_quiet = !(|ticket_live_o) && evt_fifo_empty;

`ifdef CN_CU_V4_EXEC
  // V4-16 Layer-1 combinational late-echo & generation-barrier classifier leaf.
  always_comb begin : v4_late_echo_inputs
    int le_t;
    word_t le_tile, le_slot, le_gen, le_arena, le_lgen, le_rlgen;
    v4_le_msg_valid      = st_full && (st_m == 64'(CN_MSG_CANCEL_TASK) || st_m == 64'(CN_MSG_RETIRE));
    v4_le_is_retire      = (st_m == 64'(CN_MSG_RETIRE));
    v4_le_root_eq_launch = 1'b0;
    v4_le_ticket_found   = 1'b0;
    v4_le_slot_eq        = 1'b0;
    v4_le_ctx_gen_eq     = 1'b0;
    v4_le_state_auth     = 1'b0;
    v4_le_state_live     = 1'b0;
    v4_le_retire_meta_ok = 1'b0;
    v4_wire_cancel_owner = '0;
    le_t = -1;
    le_tile = 64'd0;
    le_slot = 64'd0;
    le_gen = 64'd0;
    le_arena = 64'd0;
    le_lgen = 64'd0;
    le_rlgen = 64'd0;
    if (st_m == 64'(CN_MSG_CANCEL_TASK)) begin
      le_lgen  = stage_word(CN_OFF_CANCEL_TASK_LAUNCH_GENERATION);
      le_rlgen = stage_word(CN_OFF_CANCEL_TASK_ROOT_LAUNCH_GENERATION);
      le_slot  = stage_word(CN_OFF_CANCEL_TASK_CTX_SLOT);
      le_gen   = stage_word(CN_OFF_CANCEL_TASK_CTX_GENERATION);
      le_t     = find_ticket(le_lgen, le_rlgen,
                             stage_word(CN_OFF_CANCEL_TASK_DISPATCH_ORDINAL),
                             stage_word(CN_OFF_CANCEL_TASK_TASK_ID),
                             stage_word(CN_OFF_CANCEL_TASK_CONTEXT_HANDLE));
      // C017 CANCEL_TASK has no wire tile_id field; bind TILE_ID for endpoint classification.
      v4_wire_cancel_owner.ctx = '{tile_id: TILE_ID, ctx_slot: le_slot, ctx_generation: le_gen};
      v4_wire_cancel_owner.task_key = '{
        launch_generation:      le_lgen,
        root_launch_generation: le_rlgen,
        dispatch_ordinal:       stage_word(CN_OFF_CANCEL_TASK_DISPATCH_ORDINAL),
        task_id:                stage_word(CN_OFF_CANCEL_TASK_TASK_ID),
        context_handle:         stage_word(CN_OFF_CANCEL_TASK_CONTEXT_HANDLE)
      };
      v4_le_root_eq_launch = (le_rlgen == le_lgen);
      v4_le_ticket_found   = (le_t >= 0);
      if (le_t >= 0) begin
        v4_le_slot_eq    = (64'(tk_slot[le_t]) == le_slot);
        v4_le_ctx_gen_eq = (tk_gen[le_t] == le_gen);
        v4_le_state_auth = (tk_state[le_t] == T_AUTHORIZED);
        v4_le_state_live = (tk_state[le_t] == T_RUNNING || tk_state[le_t] == T_RECLAIMING);
      end
    end else if (st_m == 64'(CN_MSG_RETIRE)) begin
      le_lgen  = stage_word(CN_OFF_RETIRE_LAUNCH_GENERATION);
      le_rlgen = stage_word(CN_OFF_RETIRE_ROOT_LAUNCH_GENERATION);
      le_tile  = stage_word(CN_OFF_RETIRE_TILE_ID);
      le_slot  = stage_word(CN_OFF_RETIRE_CTX_SLOT);
      le_gen   = stage_word(CN_OFF_RETIRE_CTX_GENERATION);
      le_arena = stage_word(CN_OFF_RETIRE_ARENA_ALLOC_GEN);
      le_t     = find_ticket(le_lgen, le_rlgen,
                             stage_word(CN_OFF_RETIRE_DISPATCH_ORDINAL),
                             stage_word(CN_OFF_RETIRE_TASK_ID),
                             stage_word(CN_OFF_RETIRE_CONTEXT_HANDLE));
      v4_le_root_eq_launch = (le_rlgen == le_lgen);
      v4_le_ticket_found   = (le_t >= 0);
      if (le_t >= 0) begin
        v4_le_slot_eq        = (64'(tk_slot[le_t]) == le_slot);
        v4_le_ctx_gen_eq     = (tk_gen[le_t] == le_gen);
        v4_le_state_live     = (tk_state[le_t] == T_RUNNING);
        v4_le_retire_meta_ok = (le_tile == TILE_ID) && (le_arena == tk_arena[le_t]) &&
                               ts_retire_sent[tk_slot[le_t]];
      end
    end
  end

  cu_v4_late_echo_gate u_v4_late_echo_gate (
    .msg_valid_i                  (v4_le_msg_valid),
    .is_retire_i                  (v4_le_is_retire),
    .root_eq_launch_i             (v4_le_root_eq_launch),
    .ticket_found_i               (v4_le_ticket_found),
    .slot_eq_i                    (v4_le_slot_eq),
    .ctx_gen_eq_i                 (v4_le_ctx_gen_eq),
    .state_auth_i                 (v4_le_state_auth),
    .state_live_i                 (v4_le_state_live),
    .retire_meta_ok_i             (v4_le_retire_meta_ok),
    .cancel_latch_o               (v4_le_cancel_latch),
    .cancel_live_ep_o             (v4_le_cancel_live_ep),
    .cancel_stale_or_conflict_ep_o(v4_le_cancel_stale_ep),
    .retire_allow_o               (v4_le_retire_allow),
    .retire_drop_o                (v4_le_retire_drop),
    .no_live_effect_o             (v4_le_no_live_effect)
  );
`endif

  // A reply is taken only when both of its frames can be parked, so the ledger
  // is never held behind link backpressure.
  always_comb begin : reply_gate
    reply_wants_evt = lg_rsp_valid &&
      ((lc_op == L_HOLD && lg_rsp_code == L_OK) ||
       (lc_op == L_COMMIT && lg_rsp_code == L_OK) ||
       (lc_op == L_COMPENSATE && lg_rsp_code == L_COMPENSATED));
    lg_rsp_ready = lg_rsp_valid && !hold_ctrl_valid && (!reply_wants_evt || !hold_evt_valid);
    reply_fire = lg_rsp_valid && lg_rsp_ready;
  end

  // An owned frame is consumed only in a cycle that takes no ledger reply, and
  // only when every frame it produces has a place to go.
  always_comb begin : dispatch_gate
    dsp_allowed = 1'b0;
    if (st_is_owned) begin
      dsp_allowed = !reply_fire;
      if (needs_ctrl_rsp(st_m))
        dsp_allowed = dsp_allowed && ctrl_push_ready && !hold_ctrl_valid;
      if (st_m == 64'(CN_MSG_TASK_COMMIT))
        dsp_allowed = dsp_allowed && evt_push_ready && !hold_evt_valid;
    end
    dsp_fire = st_is_owned && dsp_allowed && st_release[0];
    dsp_ctrl_push = dsp_fire && dsp_ctrl_rsp;
  end

  // ------------------------------------------------------------------
  // dispatch: decode the staged owned frame and decide every effect
  // ------------------------------------------------------------------
  always_comb begin : dispatch
    word_t v_txn, v_slot, v_gen, v_pver, v_rsv, v_stripe, v_cnt, v_dir, v_rd, v_wr;
    word_t v_foff, v_bytes, v_boff, v_bbytes, v_tile, v_arena, v_phase;
    logic ok, hash_nz, ident;
    int t, f;
    dsp_apply = 1'b0;
    dsp_silent = 1'b0;
    dsp_ctrl_rsp = 1'b0;
    dsp_evt_rsp = 1'b0;
    dsp_ctrl_entry = '0;
    dsp_evt_entry = '0;
    dsp_new = 1'b0;
    dsp_hold = 1'b0;
    dsp_state_wr = 1'b0;
    dsp_state = T_FREE;
    dsp_req_wr = 1'b0;
    dsp_req = L_NONE;
    dsp_version_stale = 1'b0;
    dsp_rollback = 1'b0;
    dsp_cancel = 1'b0;
    dsp_retire_auth = 1'b0;
    dsp_final = 1'b0;
    dsp_desc_wr = 1'b0;
    dsp_desc = '0;
    dsp_desc_idx = '0;
    dsp_bind_err = 1'b0;
    dsp_bind_close = 1'b0;
    dsp_bind_count = '0;
    dsp_bind_prog = '{default: 64'd0};
    dsp_t = -1;
    dsp_slot = '0;
    dsp_cancel_port = 1'b0;
    dsp_cancel_owner = '0;
    st_release[0] = 1'b0;
    st_release[1] = fwd_ready_i[1];
    if (st_valid[0] && !st_is_owned) st_release[0] = fwd_ready_i[0];
    if (st_is_owned && dsp_allowed) begin
      dsp_apply = 1'b1;
      case (st_m[31:0])
        CN_MSG_TASK_PLAN: begin
          v_txn = stage_word(CN_OFF_TASK_PLAN_TXN_ID);
          t = find_ticket(stage_word(CN_OFF_TASK_PLAN_LAUNCH_GENERATION),
                          stage_word(CN_OFF_TASK_PLAN_ROOT_LAUNCH_GENERATION),
                          stage_word(CN_OFF_TASK_PLAN_DISPATCH_ORDINAL),
                          stage_word(CN_OFF_TASK_PLAN_TASK_ID),
                          stage_word(CN_OFF_TASK_PLAN_CONTEXT_HANDLE));
          if (!st_full) begin
            // A frame too short to carry its transaction names nothing.
            if (on_link(CN_OFF_TASK_PLAN_TXN_ID)) begin
              dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_PLAN, OUT_FAULT, 64'd0);
              dsp_ctrl_rsp = 1'b1;
            end else begin
              dsp_silent = 1'b1;
            end
            st_release[0] = 1'b1;
          end else if (stage_word(CN_OFF_TASK_PLAN_ROOT_LAUNCH_GENERATION) !=
                       stage_word(CN_OFF_TASK_PLAN_LAUNCH_GENERATION)) begin
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_PLAN, OUT_FAULT, 64'd0);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else if (ep_issue_frozen) begin
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_PLAN, OUT_WAIT, WHY_CONTROL);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else if (t >= 0) begin
            // Same transaction: replay, no effect. Another transaction on a
            // live task key: duplicate stage.
            dsp_ctrl_entry = (tk_plan_txn[t] == v_txn)
              ? mk_ack(v_txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0)
              : mk_ack(v_txn, CN_MSG_TASK_PLAN, OUT_FAULT, 64'd0);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else begin
            f = free_ticket();
            if (f < 0) begin
              dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_PLAN, OUT_WAIT, WHY_CONTROL);
            end else begin
              dsp_new = 1'b1;
              dsp_t = f;
              dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0);
            end
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end
        end
        CN_MSG_TASK_COMMIT: begin
          v_txn = stage_word(CN_OFF_TASK_COMMIT_TXN_ID);
          v_slot = stage_word(CN_OFF_TASK_COMMIT_CTX_SLOT);
          v_gen = stage_word(CN_OFF_TASK_COMMIT_CTX_GENERATION);
          v_pver = stage_word(CN_OFF_TASK_COMMIT_POOL_VERSION);
          v_rsv = stage_word(CN_OFF_TASK_COMMIT_L1_RESERVED_BYTES);
          v_stripe = stage_word(CN_OFF_TASK_COMMIT_L1_STRIPE_BYTES);
          t = find_ticket(stage_word(CN_OFF_TASK_COMMIT_LAUNCH_GENERATION),
                          stage_word(CN_OFF_TASK_COMMIT_ROOT_LAUNCH_GENERATION),
                          stage_word(CN_OFF_TASK_COMMIT_DISPATCH_ORDINAL),
                          stage_word(CN_OFF_TASK_COMMIT_TASK_ID),
                          stage_word(CN_OFF_TASK_COMMIT_CONTEXT_HANDLE));
          if (!st_full) begin
            // v5-length or otherwise short frame: never read as a smaller hold.
            if (on_link(CN_OFF_TASK_COMMIT_TXN_ID)) begin
              dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0);
              dsp_ctrl_rsp = 1'b1;
            end else begin
              dsp_silent = 1'b1;
            end
            st_release[0] = 1'b1;
          end else if (stage_word(CN_OFF_TASK_COMMIT_ROOT_LAUNCH_GENERATION) !=
                       stage_word(CN_OFF_TASK_COMMIT_LAUNCH_GENERATION)) begin
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else if (ep_issue_frozen) begin
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_WAIT, WHY_CONTROL);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else if (t < 0) begin
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else begin
            // Full-width identity of THIS hold, reservation included: a
            // replay must repeat the reservation the hold actually took.
            ident = (v_txn == tk_hold_txn[t]) && (64'(tk_slot[t]) == v_slot) &&
                    (tk_gen[t] == v_gen) && (v_pver == tk_pool_ver[t]) &&
                    (v_rsv == tk_reserved[t]) && (v_stripe == tk_stripe[t]);
            case (tk_state[t])
              T_PLANNED: begin
                // Every 64-bit field is judged before any of it is narrowed.
                if (v_txn != tk_plan_txn[t] || v_slot >= 64'(CONTEXT_COUNT) ||
                    (v_gen >> 32) != 64'd0 || v_pver != tk_pool_ver[t]) begin
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                end else if (tk_version_stale[t]) begin
                  // A replay cannot allocate under the already invalidated plan.
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_STALE, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                end else if (v_pver != pool_version) begin
                  // Same generation, drifted pool: no reservation. Report the
                  // live version and the slot's last Arena so the Group re-plans.
                  dsp_t = t;
                  dsp_version_stale = 1'b1;
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_STALE, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                  dsp_evt_entry = mk_report(v_slot, v_gen, pool_version,
                                            slot_arena[CTX_AW'(v_slot)], RPT_STALE);
                  dsp_evt_rsp = 1'b1;
                end else if (!layout_ok(v_rsv, v_stripe)) begin
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                end else begin
                  dsp_t = t;
                  dsp_hold = 1'b1;
                  dsp_state_wr = 1'b1;
                  dsp_state = T_HOLDING;
                  dsp_req_wr = 1'b1;
                  dsp_req = L_HOLD;
                end
                st_release[0] = 1'b1;
              end
              T_HOLDING: begin
                // Identical replay while the real hold is still in flight: the
                // pending owner answer replies. Anything else is not this hold.
                if (!ident) begin
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                end
                st_release[0] = 1'b1;
              end
              T_HELD, T_PREPARING, T_BOUND: begin
                dsp_ctrl_entry = ident ? mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_HOLD_READY, 64'd0)
                                       : mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0);
                dsp_ctrl_rsp = 1'b1;
                st_release[0] = 1'b1;
              end
              default: begin
                dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0);
                dsp_ctrl_rsp = 1'b1;
                st_release[0] = 1'b1;
              end
            endcase
          end
        end
        CN_MSG_TASK_BIND_DESC: begin
          // Never ACKed alone. The record names its ticket by the FULL hold
          // identity; a frame that did not carry that tuple on the link, or
          // that matches no single live reservation, selects no ticket and
          // changes nothing.
          v_txn = stage_word(CN_OFF_TASK_BIND_DESC_TXN_ID);
          v_slot = stage_word(CN_OFF_TASK_BIND_DESC_CTX_SLOT);
          v_gen = stage_word(CN_OFF_TASK_BIND_DESC_CTX_GENERATION);
          if (on_link(CN_OFF_TASK_BIND_DESC_CTX_GENERATION)) t = find_held(v_txn, v_slot, v_gen);
          else begin
            t = -1;
            dsp_silent = 1'b1;
          end
          st_release[0] = 1'b1;
          if (t >= 0) begin
            dsp_t = t;
            dsp_slot = tk_slot[t];
            v_dir = stage_word(CN_OFF_TASK_BIND_DESC_DIR_IN);
            v_rd = stage_word(CN_OFF_TASK_BIND_DESC_READABLE);
            v_wr = stage_word(CN_OFF_TASK_BIND_DESC_WRITABLE);
            v_foff = stage_word(CN_OFF_TASK_BIND_DESC_FRAME_OFFSET);
            v_bytes = stage_word(CN_OFF_TASK_BIND_DESC_BYTES);
            v_boff = stage_word(CN_OFF_TASK_BIND_DESC_BINDING_OFFSET);
            v_bbytes = stage_word(CN_OFF_TASK_BIND_DESC_BINDING_BYTES);
            // Only the full generated layout is a record, only the NEXT index
            // of a still-open table is legal, and both extents must hold.
            ok = st_full && (tk_state[t] == T_HELD) && (v_bytes != 64'd0) &&
                 (stage_word(CN_OFF_TASK_BIND_DESC_DESC_INDEX) == 64'(ld_count[dsp_slot])) &&
                 (64'(ld_count[dsp_slot]) < 64'(DESC_SLOTS)) &&
                 (v_dir <= 64'd1) && (v_rd <= 64'd1) && (v_wr <= 64'd1) &&
                 ((v_dir == 64'd1) ? (v_rd == 64'd1) : (v_wr == 64'd1)) &&
                 extent_fits(v_bytes, v_foff, tk_reserved[t]) && extent_fits(v_bytes, v_boff, v_bbytes);
`ifdef CN_CU_EXEC_N1
            if (cu_exec_session_i) begin
              ok = ok && v_bbytes <= (64'd1 << 32) && tk_reserved[t] <= 64'hffff_ffff &&
                   stage_word(CN_OFF_TASK_BIND_DESC_BINDING_ID) <= 64'hffff_ffff &&
                   stage_word(CN_OFF_TASK_BIND_DESC_BINDING_GENERATION) <= 64'hffff_ffff;
            end
`endif
            if (ok) begin
              dsp_desc_wr = 1'b1;
              dsp_desc_idx = ld_count[dsp_slot][DESC_AW-1:0];
              dsp_desc = '{bytes: v_bytes, frame_offset: v_foff, binding_bytes: v_bbytes,
                           binding_offset: v_boff,
                           binding_generation: stage_word(CN_OFF_TASK_BIND_DESC_BINDING_GENERATION),
                           binding_id: stage_word(CN_OFF_TASK_BIND_DESC_BINDING_ID),
                           writable: v_wr[0], readable: v_rd[0], dir_in: v_dir[0]};
            end else begin
              // Malformed owner-matched record: latched, the stream is known bad.
              dsp_bind_err = 1'b1;
            end
          end
        end
        CN_MSG_TASK_BIND: begin
          v_txn = stage_word(CN_OFF_TASK_BIND_TXN_ID);
          v_cnt = stage_word(CN_OFF_TASK_BIND_DESC_COUNT);
          t = find_held(v_txn, stage_word(CN_OFF_TASK_BIND_CTX_SLOT),
                        stage_word(CN_OFF_TASK_BIND_CTX_GENERATION));
          ok = 1'b0;
          hash_nz = 1'b0;
          for (int i = 0; i < BIND_HASH_W; i++)
            if (stage_word(CN_OFF_TASK_BIND_PACKAGE_HASH + i) != 64'd0) hash_nz = 1'b1;
          if (t >= 0 && !ld_bind_err[tk_slot[t]] && st_full) begin
            if (tk_state[t] == T_BOUND || tk_state[t] == T_PREPARING) begin
              // Immutable record: a replay is harmless only when EVERY identity
              // word and desc_count compare equal.
              ok = (v_cnt == tk_bind_count[t]);
              for (int i = 0; i < BIND_ID_W; i++)
                if (stage_word(CN_OFF_TASK_BIND_PROGRAM_ID + i) != ld_prog[tk_slot[t]][i]) ok = 1'b0;
            end else if (tk_state[t] == T_HELD) begin
              // First bind: well-formed identity and the EXACT number of stored
              // records. Protocol ledger only: no residency is asserted here.
              ok = hash_nz && (stage_word(CN_OFF_TASK_BIND_PROGRAM_ID) != 64'd0) &&
                   (stage_word(CN_OFF_TASK_BIND_VERSION) != 64'd0) &&
                   (v_cnt == 64'(ld_count[tk_slot[t]]));
              if (ok) begin
                dsp_t = t;
                dsp_slot = tk_slot[t];
                dsp_bind_close = 1'b1;
                dsp_bind_count = v_cnt;
                for (int i = 0; i < BIND_ID_W; i++)
                  dsp_bind_prog[i] = stage_word(CN_OFF_TASK_BIND_PROGRAM_ID + i);
                dsp_state_wr = 1'b1;
                dsp_state = T_PREPARING;
                dsp_req_wr = 1'b1;
                dsp_req = L_PREPARE;
              end
            end
          end
          if (ok) begin
            // While the real Frame is still preparing, the pending reply answers.
            if (tk_state[t] == T_BOUND) begin
              dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0);
              dsp_ctrl_rsp = 1'b1;
            end
          end else begin
            // A short frame only faults; a refused bind changes nothing.
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0);
            dsp_ctrl_rsp = 1'b1;
          end
          st_release[0] = 1'b1;
        end
        CN_MSG_TASK_COMMIT_FINAL: begin
          v_txn = stage_word(CN_OFF_TASK_COMMIT_FINAL_TXN_ID);
          v_slot = stage_word(CN_OFF_TASK_COMMIT_FINAL_CTX_SLOT);
          v_gen = stage_word(CN_OFF_TASK_COMMIT_FINAL_CTX_GENERATION);
          t = find_ticket(stage_word(CN_OFF_TASK_COMMIT_FINAL_LAUNCH_GENERATION),
                          stage_word(CN_OFF_TASK_COMMIT_FINAL_ROOT_LAUNCH_GENERATION),
                          stage_word(CN_OFF_TASK_COMMIT_FINAL_DISPATCH_ORDINAL),
                          stage_word(CN_OFF_TASK_COMMIT_FINAL_TASK_ID),
                          stage_word(CN_OFF_TASK_COMMIT_FINAL_CONTEXT_HANDLE));
          if (!st_full) begin
            if (on_link(CN_OFF_TASK_COMMIT_FINAL_TXN_ID)) begin
              dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0);
              dsp_ctrl_rsp = 1'b1;
            end else begin
              dsp_silent = 1'b1;
            end
            st_release[0] = 1'b1;
          end else if (stage_word(CN_OFF_TASK_COMMIT_FINAL_ROOT_LAUNCH_GENERATION) !=
                       stage_word(CN_OFF_TASK_COMMIT_FINAL_LAUNCH_GENERATION) || t < 0) begin
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else if (ep_issue_frozen) begin
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_WAIT, WHY_CONTROL);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else begin
            // Full-width match: an old, aliased or mismatched transaction must
            // never authorize the hold.
            ident = (v_txn == tk_hold_txn[t]) && (64'(tk_slot[t]) == v_slot) && (tk_gen[t] == v_gen);
            case (tk_state[t])
              T_BOUND: begin
                if (!ident) begin
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_STALE, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                end else begin
                  dsp_t = t;
                  dsp_final = 1'b1;
                  dsp_state_wr = 1'b1;
                  dsp_state = T_COMMITTING;
                  dsp_req_wr = 1'b1;
                  dsp_req = L_COMMIT;
                end
                st_release[0] = 1'b1;
              end
              T_HELD, T_PREPARING: begin
                // FINAL always needs the closed launch table: never bound, or
                // a malformed record latched, fails closed here. Pre-FINAL.
                dsp_ctrl_entry = ident ? mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0)
                                       : mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_STALE, 64'd0);
                dsp_ctrl_rsp = 1'b1;
                st_release[0] = 1'b1;
              end
              T_COMMITTING: begin
                // Identical replay while the irrevocable step is in flight.
                if (!ident) begin
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                end
                st_release[0] = 1'b1;
              end
              T_AUTHORIZED, T_RUNNING, T_RECLAIMING: begin
                // Replay of the authorized FINAL: re-ACK only, no second effect.
                dsp_ctrl_entry = (ident && v_txn == tk_final_txn[t])
                  ? mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0)
                  : mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0);
                dsp_ctrl_rsp = 1'b1;
                st_release[0] = 1'b1;
              end
              default: begin
                dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0);
                dsp_ctrl_rsp = 1'b1;
                st_release[0] = 1'b1;
              end
            endcase
          end
        end
        CN_MSG_TICKET_ROLLBACK: begin
          v_txn = stage_word(CN_OFF_TICKET_ROLLBACK_TXN_ID);
          v_slot = stage_word(CN_OFF_TICKET_ROLLBACK_CTX_SLOT);
          v_gen = stage_word(CN_OFF_TICKET_ROLLBACK_CTX_GENERATION);
          t = find_ticket(stage_word(CN_OFF_TICKET_ROLLBACK_LAUNCH_GENERATION),
                          stage_word(CN_OFF_TICKET_ROLLBACK_ROOT_LAUNCH_GENERATION),
                          stage_word(CN_OFF_TICKET_ROLLBACK_DISPATCH_ORDINAL),
                          stage_word(CN_OFF_TICKET_ROLLBACK_TASK_ID),
                          stage_word(CN_OFF_TICKET_ROLLBACK_CONTEXT_HANDLE));
          if (!st_full) begin
            if (on_link(CN_OFF_TICKET_ROLLBACK_TXN_ID)) begin
              dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TICKET_ROLLBACK, OUT_FAULT, 64'd0);
              dsp_ctrl_rsp = 1'b1;
            end else begin
              dsp_silent = 1'b1;
            end
            st_release[0] = 1'b1;
          end else if (stage_word(CN_OFF_TICKET_ROLLBACK_ROOT_LAUNCH_GENERATION) !=
                       stage_word(CN_OFF_TICKET_ROLLBACK_LAUNCH_GENERATION)) begin
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TICKET_ROLLBACK, OUT_FAULT, 64'd0);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else if (t < 0) begin
            dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TICKET_ROLLBACK, OUT_STALE, 64'd0);
            dsp_ctrl_rsp = 1'b1;
            st_release[0] = 1'b1;
          end else begin
            dsp_t = t;
            case (tk_state[t])
              T_PLANNED: begin
                if (v_txn != tk_plan_txn[t]) begin
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TICKET_ROLLBACK, OUT_STALE, 64'd0);
                end else begin
                  // Nothing was ever held: the release is the answer itself.
                  dsp_state_wr = 1'b1;
                  dsp_state = T_FREE;
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0);
                end
                dsp_ctrl_rsp = 1'b1;
                st_release[0] = 1'b1;
              end
              T_HOLDING: begin
                // The hold is still in flight: answered when the owner settles.
                if (v_txn != tk_plan_txn[t] || 64'(tk_slot[t]) != v_slot || tk_gen[t] != v_gen) begin
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TICKET_ROLLBACK, OUT_STALE, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                end else if (!tk_rollback_req[t]) begin
                  dsp_rollback = 1'b1;
                end
                st_release[0] = 1'b1;
              end
              T_HELD, T_PREPARING, T_BOUND: begin
                // An old or aliased transaction must never release a newer hold.
                if (v_txn != tk_hold_txn[t] || 64'(tk_slot[t]) != v_slot || tk_gen[t] != v_gen) begin
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TICKET_ROLLBACK, OUT_STALE, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                end else if (!tk_rollback_req[t]) begin
                  dsp_rollback = 1'b1;
                  // A Frame still preparing is released after its own reply.
                  if (tk_state[t] != T_PREPARING) begin
                    dsp_req_wr = 1'b1;
                    dsp_req = L_COMPENSATE;
                  end
                end
                st_release[0] = 1'b1;
              end
              T_COMMITTING: begin
                // Authorization already in flight: answered when it settles.
                if (v_txn != tk_hold_txn[t] || 64'(tk_slot[t]) != v_slot || tk_gen[t] != v_gen) begin
                  dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TICKET_ROLLBACK, OUT_STALE, 64'd0);
                  dsp_ctrl_rsp = 1'b1;
                end else if (!tk_rollback_req[t]) begin
                  dsp_rollback = 1'b1;
                end
                st_release[0] = 1'b1;
              end
              default: begin
                // Post-FINAL authorization is irreversible: cancel / drain is
                // the only path.
                dsp_ctrl_entry = mk_ack(v_txn, CN_MSG_TICKET_ROLLBACK, OUT_FAULT, 64'd0);
                dsp_ctrl_rsp = 1'b1;
                st_release[0] = 1'b1;
              end
            endcase
          end
        end
        CN_MSG_CANCEL_TASK: begin
          // No ACK exists. Honored only on an authorized ticket with a
          // full-width slot / generation match: a pre-FINAL cancel finds no
          // live Task (compensation is the only close) and changes nothing.
          v_slot = stage_word(CN_OFF_CANCEL_TASK_CTX_SLOT);
          v_gen = stage_word(CN_OFF_CANCEL_TASK_CTX_GENERATION);
          t = find_ticket(stage_word(CN_OFF_CANCEL_TASK_LAUNCH_GENERATION),
                          stage_word(CN_OFF_CANCEL_TASK_ROOT_LAUNCH_GENERATION),
                          stage_word(CN_OFF_CANCEL_TASK_DISPATCH_ORDINAL),
                          stage_word(CN_OFF_CANCEL_TASK_TASK_ID),
                          stage_word(CN_OFF_CANCEL_TASK_CONTEXT_HANDLE));
          st_release[0] = 1'b1;
`ifdef CN_CU_V4_EXEC
          if (v4_le_cancel_latch) begin
            dsp_t = t;
            dsp_cancel = 1'b1;
          end else if (v4_le_cancel_live_ep) begin
            dsp_cancel_port = 1'b1;
            dsp_cancel_owner = ticket_owner(t);
          end else if (cu_exec_session_i && v4_le_cancel_stale_ep) begin
            // Route settled/unmatched/mismatched CANCEL_TASK to reset_endpoint so
            // CC_STALE / CC_CONFLICT are classified and counted with zero live effect.
            dsp_cancel_port = 1'b1;
            dsp_cancel_owner = v4_wire_cancel_owner;
          end
`else
          if (t >= 0 && st_full &&
              stage_word(CN_OFF_CANCEL_TASK_ROOT_LAUNCH_GENERATION) ==
              stage_word(CN_OFF_CANCEL_TASK_LAUNCH_GENERATION) &&
              64'(tk_slot[t]) == v_slot && tk_gen[t] == v_gen) begin
            if (tk_state[t] == T_AUTHORIZED) begin
              // Not started yet: latched, the abort follows the START.
              dsp_t = t;
              dsp_cancel = 1'b1;
            end else if (tk_state[t] == T_RUNNING || tk_state[t] == T_RECLAIMING) begin
              // The reset endpoint classifies it against the live bindings
              // and owns the single abort writer port.
              dsp_cancel_port = 1'b1;
              dsp_cancel_owner = ticket_owner(t);
            end
          end
`endif
        end
        CN_MSG_RETIRE: begin
          // Honored only while the terminal store has OBSERVED its
          // RETIRE_READY fire (the ticket is still RUNNING then) and the FULL
          // immutable identity matches: tile, slot, generation and the exact
          // Arena generation this Tile reported. Anything else reclaims
          // nothing and produces no terminal.
          v_tile = stage_word(CN_OFF_RETIRE_TILE_ID);
          v_slot = stage_word(CN_OFF_RETIRE_CTX_SLOT);
          v_gen = stage_word(CN_OFF_RETIRE_CTX_GENERATION);
          v_arena = stage_word(CN_OFF_RETIRE_ARENA_ALLOC_GEN);
          t = find_ticket(stage_word(CN_OFF_RETIRE_LAUNCH_GENERATION),
                          stage_word(CN_OFF_RETIRE_ROOT_LAUNCH_GENERATION),
                          stage_word(CN_OFF_RETIRE_DISPATCH_ORDINAL),
                          stage_word(CN_OFF_RETIRE_TASK_ID),
                          stage_word(CN_OFF_RETIRE_CONTEXT_HANDLE));
          st_release[0] = 1'b1;
`ifdef CN_CU_V4_EXEC
          if (v4_le_retire_allow) begin
            dsp_t = t;
            dsp_retire_auth = 1'b1;
            dsp_state_wr = 1'b1;
            dsp_state = T_RECLAIMING;
          end
`else
          if (t >= 0 && st_full &&
              stage_word(CN_OFF_RETIRE_ROOT_LAUNCH_GENERATION) ==
              stage_word(CN_OFF_RETIRE_LAUNCH_GENERATION) &&
              v_tile == TILE_ID && 64'(tk_slot[t]) == v_slot && tk_gen[t] == v_gen &&
              v_arena == tk_arena[t] && tk_state[t] == T_RUNNING &&
              ts_retire_sent[tk_slot[t]]) begin
            dsp_t = t;
            dsp_retire_auth = 1'b1;
            dsp_state_wr = 1'b1;
            dsp_state = T_RECLAIMING;
          end
`endif
        end
        CN_MSG_RUN_BEGIN: begin
          // Presented to the epoch owner once (dsp_run_begin below); it never
          // replies. Like the sealed fixture, an epoch the Tile cannot admit
          // now (a ticket or an EVENT byte still owed) is not parked on the link.
          st_release[0] = 1'b1;
        end
        CN_MSG_RESET_PHASE_REQ: begin
          // Held on the link until the epoch owner consumes it (accept,
          // absorbed replay or reject); a word outside the frozen phase
          // order is consumed here and executes nothing.
          st_release[0] = st_req_legal ? ep_req_ready : 1'b1;
        end
        default: begin
          dsp_apply = 1'b0;
        end
      endcase
    end
  end

  // ------------------------------------------------------------------
  // helper TASK_RET (STOP): consumed the cycle it is offered. Accepted only
  // for the started Task whose FULL owner it names and that holds no STOP
  // yet; the intent then lives on that ticket until its own DRAIN. Anything
  // else is a reject: the helper keeps nothing accepted and faults itself.
  // ------------------------------------------------------------------
  always_comb begin : task_ret_view
    ret_match = 1'b0;
    ret_tix = '0;
    for (int i = 0; i < TICKET_ENTRIES; i++) begin
      if (!ret_match && tk_state[i] == T_RUNNING && !tk_cancel[i] &&
          !ts_aborted[tk_slot[i]] && ticket_owner(i) == task_ret_owner_i) begin
        ret_match = 1'b1;
        ret_tix = TIX_W'(i);
      end
    end
    task_ret_ready_o = 1'b1;
    task_ret_reject_o = task_ret_valid_i && (!ret_match || tk_ret_intent[int'(ret_tix)]);
  end

  // phase ingress: one round-robin pick per cycle, the terminal store judges
  // the full owner; a producer holds its request until its ready
  // ------------------------------------------------------------------
  always_comb begin : phase_pick
    int unsigned idx;
    ph_pick = 1'b0;
    ph_sel = '0;
    for (int k = 0; k < CONTEXT_COUNT; k++) begin
      idx = (int'(ph_ptr) + k) % CONTEXT_COUNT;
      if (!ph_pick && phase_req_valid_i[idx]) begin
        ph_pick = 1'b1;
        ph_sel = CTX_AW'(idx);
      end
    end
    ts_phase_in_valid = ph_pick && !ep_issue_frozen;
    ts_phase_in_owner = phase_req_owner_i[ph_sel];
    ts_phase_in_direction = phase_req_direction_i[ph_sel];
  end
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : phase_ready
    assign phase_req_ready_o[c] =
      (c == int'(ph_sel)) && ts_phase_in_valid && ts_phase_in_ready;
  end

  // ------------------------------------------------------------------
  // terminal store commands. One per cycle, and each is issued only when the
  // store will accept it in that cycle: absent evidence is never parked on the
  // port where it would block another Context's START / RETIRE / FINISH.
  // ------------------------------------------------------------------
  // START records already committed, ACKed work; it must survive a later
  // FREEZE so cancellation can drain it. It is not execution authorization:
  // ctx_executable_o and phase ingress remain frozen independently.
  for (genvar i = 0; i < TICKET_ENTRIES; i++) begin : authorized_starts
    assign authorized_start[i] = tk_state[i] == T_AUTHORIZED && tk_start_owed[i];
  end
  always_comb begin : terminal_pick
    int unsigned c;
    cmd_valid = 1'b0;
    cmd_tix = '0;
    cmd_kind = CMD_START;
    cmd_owner = '0;
    cmd_exec_drained = 1'b0;
    cmd_no_old_inflight = 1'b0;
    cmd_region_ended = 1'b0;
    cmd_local_reclaimed = 1'b0;
    cmd_w4_closed = 1'b0;
    cmd_finish_status = TS_DONE;
    cmd_drain_seq = 64'd0;
    cmd_fault_ref = 64'd0;
    for (int i = 0; i < TICKET_ENTRIES; i++) begin
      if (!cmd_valid) begin
        c = int'(tk_slot[i]);
        if (authorized_start[i]) begin
          cmd_valid = 1'b1;
          cmd_tix = TIX_W'(i);
          cmd_kind = CMD_START;
          cmd_owner = ticket_owner(i);
        end else if (tk_state[i] == T_RUNNING && !tk_drain_issued[i] && drain_ready(i)) begin
          cmd_valid = 1'b1;
          cmd_tix = TIX_W'(i);
          cmd_kind = CMD_DRAIN;
          cmd_owner = ticket_owner(i);
          cmd_exec_drained = backend_drained_i[c];
          cmd_no_old_inflight = !w4_old_inflight_i[c];
          cmd_region_ended = region_ended_i[c];
          cmd_drain_seq = drain_seq + 64'd1;
        end else if (tk_state[i] == T_RECLAIMING && tk_retire_auth[i] && !tk_ts_retired[i]) begin
          cmd_valid = 1'b1;
          cmd_tix = TIX_W'(i);
          cmd_kind = CMD_RETIRE;
          cmd_owner = ticket_owner(i);
        end else if (tk_state[i] == T_RECLAIMING && tk_reclaimed[i] &&
                     !tk_finish_issued[i] && w4_closed_i[c]) begin
          cmd_valid = 1'b1;
          cmd_tix = TIX_W'(i);
          cmd_kind = CMD_FINISH;
          cmd_owner = ticket_owner(i);
          cmd_local_reclaimed = 1'b1;
          cmd_w4_closed = 1'b1;
          cmd_finish_status = TS_DONE;
        end
      end
    end
  end

  // ------------------------------------------------------------------
  // abort writer: the reset endpoint (sweep / functional cancel) first, then
  // a buffered external fault, then the endpoint's
  // own latched pre-START cancel
  // ------------------------------------------------------------------
  always_comb begin : own_abort
    own_abort_valid = 1'b0;
    own_abort_tix = '0;
    own_abort_owner = '0;
    own_abort_status = TS_RESET;
    own_abort_ref = 64'd0;
    for (int i = 0; i < TICKET_ENTRIES; i++) begin
      if (!own_abort_valid && tk_state[i] == T_RUNNING && !tk_abort_sent[i] && tk_cancel[i]) begin
        own_abort_valid = 1'b1;
        own_abort_tix = TIX_W'(i);
        own_abort_owner = ticket_owner(i);
        own_abort_status = TS_RESET;
        own_abort_ref = 64'd0;
      end
    end
  end
  assign ext_present = ext_p_valid && !ep_abort_valid;
  assign own_abort_present = own_abort_valid && !ep_abort_valid && !ext_p_valid;
  assign fault_abort_ready_o = !ext_p_valid || ext_present;
  assign ts_abort_valid = ep_abort_valid || ext_p_valid || own_abort_valid;
  assign ts_abort_owner = ep_abort_valid ? ep_abort_owner : ext_p_valid ? ext_p_owner : own_abort_owner;
  assign ts_abort_status = ep_abort_valid ? ep_abort_status : ext_p_valid ? ext_p_status : own_abort_status;
  assign ts_abort_ref = ep_abort_valid ? ep_abort_ref : ext_p_valid ? ext_p_ref : own_abort_ref;
  assign ep_drain_evidence = {(!( |ts_phase_pending) && !phase_link_pending &&
                               evt_fifo_empty && !hold_evt_valid && post_event_clear_i),
                              drain_evidence_i};
  // The epoch owner's request/run inputs are plain functions of the inbound
  // stage (never of the decoder that also reads the owner's status), so no
  // combinational path runs from a decode back into that same decode.
  assign dsp_reset_req = st_is_owned && st_req_legal && !reply_fire;
  assign dsp_run_begin = st_is_owned && st_run_legal && endpoint_quiet && !reply_fire;
  assign reset_req_reject_o = dsp_reset_req && ep_req_ready && ep_req_reject;
  always_comb begin : reset_req_view
    word_t v_phase;
    v_phase = stage_word(CN_OFF_RESET_PHASE_REQ_PHASE);
    // A word above the frozen phase order never reaches the epoch owner: the
    // dispatch consumes that frame without executing anything.
    ep_req_phase = (v_phase <= 64'd6) ? reset_phase_t'(v_phase[2:0]) : RP_FREEZE;
  end

  // ------------------------------------------------------------------
  // ledger client: one command at a time, records streamed, reply consumed
  // only when its frames can be parked
  // ------------------------------------------------------------------
  always_comb begin : ledger_client
    int unsigned t;
    logic [DESC_AW-1:0] k;
    t = int'(lc_tix);
    lg_cmd_valid = (lc_state == LC_CMD);
    lg_cmd_op = lc_op;
    lg_cmd_ctx = tk_slot[t];
    lg_cmd_ctx_generation = tk_gen[t];
    lg_cmd_ticket = tk_hold_txn[t];
    // The ledger holds the profile generation the hold was taken under; the
    // live one is presented exactly at that HOLD.
    lg_cmd_profile_generation = (lc_op == L_HOLD) ? profile_generation_i : tk_profile_gen[t];
    lg_cmd_owner = tk_hold_txn[t];
    lg_cmd_view_alloc_id = 64'd0;
    lg_cmd_arena_alloc_gen = (lc_op == L_RETIRE || lc_op == L_COMPLETION_ACK) ? tk_arena[t] : 64'd0;
    lg_cmd_reserved_bytes = ADDR_AW'(tk_reserved[t]);
    lg_cmd_logical = '0;
    lg_cmd_arena_offset = '0;
    lg_cmd_base_addr = '0;
    lg_cmd_alignment = BYTE_AW'(tk_stripe[t]);
    lg_cmd_stripe = BYTE_AW'(tk_stripe[t]);
    lg_cmd_seg_count = (lc_op == L_HOLD && tk_reserved[t] != 64'd0) ? (BANK_AW + 1)'(BANKS) : '0;
    lg_cmd_layout_count = (lc_op == L_PREPARE) ? tk_bind_count[t] : 64'd0;
    lg_cmd_slot_mask = (lc_op == L_HOLD) ? '1 : '0;
    lg_cmd_slot = '0;
    lc_rec_count = 0;
    if (lc_op == L_HOLD) lc_rec_count = (tk_reserved[t] != 64'd0) ? BANKS : 0;
    if (lc_op == L_PREPARE) lc_rec_count = int'(tk_bind_count[t]);
    k = (lc_op == L_PREPARE) ? lc_rec_idx[DESC_AW-1:0] : '0;
    lg_rec_valid = (lc_state == LC_REC);
    // HOLD: the uniform per-bank reservation. PREPARE: the stored launch
    // record k as Frame slot k (arena offset = its frame_offset).
    lg_rec_bank = (lc_op == L_HOLD) ? (BANK_AW + 1)'(lc_rec_idx) : '0;
    lg_rec_size = (lc_op == L_HOLD) ? per_bank(tk_reserved[t]) : '0;
    lg_rec_slot = (lc_op == L_PREPARE) ? (SLOT_AW + 1)'(lc_rec_idx) : '0;
    lg_rec_arena_offset = (lc_op == L_PREPARE) ? ADDR_AW'(ld_rec[tk_slot[t]][k].frame_offset) : '0;
    lg_rec_logical = (lc_op == L_PREPARE) ? ADDR_AW'(ld_rec[tk_slot[t]][k].bytes) : '0;
`ifdef CN_CU_EXEC_N1
    // CU records are transfer capabilities, not physical Frame slots. W1 reserves the whole
    // private Frame once; the verified program table and the live binding bound every move.
    if(cu_exec_session_i && lc_op==L_PREPARE) begin
      lg_cmd_layout_count=64'd1;lc_rec_count=1;lg_rec_slot='0;lg_rec_arena_offset='0;
      lg_rec_logical=ADDR_AW'(tk_reserved[t]);
    end
`endif
  end

  // ------------------------------------------------------------------
  // Core-facing views (pure projections of the ticket table and the owners)
  // ------------------------------------------------------------------
  always_comb begin : ctx_view
    int t;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      t = ticket_in_slot(c);
`ifdef CN_CU_EXEC_N1
      cu_final_valid_o[c] = 1'b0;
      cu_final_key_o[c*448+:448] = '0;
      cu_old_terminal_o[c] = 1'b0;
      if (t >= 0) begin
        // DRAIN accepted through external TASK_COMPLETION and the ledger's
        // COMPLETION_ACK reply. A fresh START awaiting its first advance
        // also has a live terminal-store slot, but owes no old terminal.
        cu_old_terminal_o[c] = tk_drain_issued[t];
        cu_final_valid_o[c] = tk_state[t]==T_BOUND && ld_closed[c] && !ld_bind_err[c] && !tk_rollback_req[t];
        cu_final_key_o[c*448+:448] = {tk_gen[t],tk_hold_txn[t],ticket_owner(t).task_key.context_handle,
          ticket_owner(t).task_key.task_id,ticket_owner(t).task_key.dispatch_ordinal,
          ticket_owner(t).task_key.root_launch_generation,ticket_owner(t).task_key.launch_generation};
      end
`endif
      if (t >= 0) begin
        ctx_final_committed_o[c] = (tk_state[t] == T_AUTHORIZED || tk_state[t] == T_RUNNING ||
                                    tk_state[t] == T_RECLAIMING);
        ctx_accepted_o[c] = (tk_state[t] == T_RUNNING);
        ctx_cancelled_o[c] = ctx_accepted_o[c] && (tk_cancel[t] || ts_aborted[c]);
        place_ctx_generation_o[c*64 +: 64] = tk_gen[t];
        place_arena_generation_o[c*64 +: 64] = tk_arena[t];
        place_reserved_bytes_o[c*64 +: 64] = tk_reserved[t];
        place_stripe_bytes_o[c*64 +: 64] = tk_stripe[t];
        ctx_owner_o[c] = ticket_owner(t);
      end else begin
        ctx_final_committed_o[c] = 1'b0;
        ctx_accepted_o[c] = 1'b0;
        ctx_cancelled_o[c] = 1'b0;
        place_ctx_generation_o[c*64 +: 64] = 64'd0;
        place_arena_generation_o[c*64 +: 64] = 64'd0;
        place_reserved_bytes_o[c*64 +: 64] = 64'd0;
        place_stripe_bytes_o[c*64 +: 64] = 64'd0;
        ctx_owner_o[c] = '0;
      end
      place_valid_o[c] = ctx_final_committed_o[c] && (lg_dbg_ctx_state[c*4 +: 2] == LC_BOUND);
      ctx_ledger_state_o[c*2 +: 2] = lg_dbg_ctx_state[c*4 +: 2];
      ctx_frame_state_o[c*4 +: 4] = lg_dbg_frame_state[c*4 +: 4];
      launch_closed_o[c] = ld_closed[c] && !ld_bind_err[c];
      launch_count_o[c*64 +: 64] = 64'(ld_count[c]);
      lg_exec_drained[c] = backend_drained_i[c] && !launch_pending_i[c] && w6_idle_i[c];
    end
  end
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : placement
    // Launch resolves program_ready from acceptance. Keep the reverse
    // dependency out of the ticket/owner projection.
    assign ctx_executable_o[c] = ctx_accepted_o[c] && !ctx_cancelled_o[c] &&
        program_ready_i[c] && fetch_gate_open_i[c] && !ep_issue_frozen;
    for (genvar b = 0; b < BANKS; b++) begin : bank
      assign place_bank_base_o[(c*BANKS + b)*BYTE_AW +: BYTE_AW] = lg_dbg_cres_start[(c*BANKS + b)*BYTE_AW +: BYTE_AW];
      assign place_bank_bytes_o[(c*BANKS + b)*BYTE_AW +: BYTE_AW] = lg_dbg_cres_size[(c*BANKS + b)*BYTE_AW +: BYTE_AW];
    end
    for (genvar k = 0; k < DESC_SLOTS; k++) begin : desc
      // C049: the export is the Task's DENSE table of exactly ld_count[c]
      // records. Slots beyond the current count are masked to zero even if a
      // previous Task on the same slot left ld_rec bytes there (the HOLD
      // reply path clears the count, not every record), so a 3->2 same-slot
      // reuse can never export a stale third record to the launch capture,
      // its binding install or its event allocation.
      assign launch_desc_flat_o[(c*DESC_SLOTS + k)*DESC_W +: DESC_W] =
        (k < int'(ld_count[c])) ? ld_rec[c][k] : '0;
    end
  end
  always_comb begin : program_view
    for (int c = 0; c < CONTEXT_COUNT; c++)
      for (int w = 0; w < BIND_ID_W; w++)
        launch_program_flat_o[(c*BIND_ID_W + w)*64 +: 64] = ld_prog[c][w];
  end
  // The C029 invalidation interface in the bank's own field widths. The
  // ledger only ever names banks and byte addresses inside its reservations.
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : invalidation
    assign inv_valid_o[c] = lg_inv_valid[c];
    assign inv_bank_o[c] = BANK_IDX_W'(lg_inv_bank[c*(BANK_AW + 1) +: BANK_IDX_W]);
    assign inv_addr_o[c] = BANK_ADDR_W'(lg_inv_addr[c*BYTE_AW +: BANK_ADDR_W]);
    assign inv_len_o[c] = BANK_LEN_W'(lg_inv_len[c*BYTE_AW +: BANK_LEN_W]);
    assign inv_alloc_o[c*64 +: 64] = lg_inv_alloc[c*ID_W +: ID_W];
    assign inv_gen_o[c*64 +: 64] = lg_inv_gen[c*ID_W +: ID_W];
  end

  // ------------------------------------------------------------------
  // owners
  // ------------------------------------------------------------------
  arena_ledger #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .ID_W(ID_W), .ACTIVE_PROFILE_IDX(ACTIVE_PROFILE_IDX)
  ) ledger (
    .clk(clk), .rst_n(rst_n),
    .cmd_valid(lg_cmd_valid), .cmd_ready(lg_cmd_ready), .cmd_op(lg_cmd_op), .cmd_ctx(lg_cmd_ctx),
    .cmd_ctx_generation(lg_cmd_ctx_generation), .cmd_ticket(lg_cmd_ticket),
    .cmd_profile_generation(lg_cmd_profile_generation),
    .cmd_owner(lg_cmd_owner), .cmd_view_alloc_id(lg_cmd_view_alloc_id),
    .cmd_arena_alloc_gen(lg_cmd_arena_alloc_gen),
    .cmd_reserved_bytes(lg_cmd_reserved_bytes), .cmd_logical(lg_cmd_logical),
    .cmd_arena_offset(lg_cmd_arena_offset), .cmd_base_addr(lg_cmd_base_addr),
    .cmd_alignment(lg_cmd_alignment), .cmd_stripe(lg_cmd_stripe),
    .cmd_seg_count(lg_cmd_seg_count), .cmd_layout_count(lg_cmd_layout_count),
    .cmd_slot_mask(lg_cmd_slot_mask), .cmd_slot(lg_cmd_slot),
    .rec_valid(lg_rec_valid), .rec_ready(lg_rec_ready), .rec_bank(lg_rec_bank),
    .rec_size(lg_rec_size), .rec_slot(lg_rec_slot),
    .rec_arena_offset(lg_rec_arena_offset), .rec_logical(lg_rec_logical),
    .rsp_valid(lg_rsp_valid), .rsp_ready(lg_rsp_ready), .rsp_code(lg_rsp_code), .rsp_latency(),
    .rsp_arena_gen(lg_rsp_arena_gen), .rsp_view_alloc_id(lg_rsp_view_alloc_id), .rsp_ctx(lg_rsp_ctx),
    .profile_generation_i(profile_generation_i),
    .exec_drained(lg_exec_drained), .exec_drained_generation_i(backend_drained_generation_i),
    .completion_valid(), .retire_ready(lg_retire_ready),
    .completion_ctx_generation(), .completion_arena_gen(), .completion_ticket(),
    .inv_valid_o(lg_inv_valid), .inv_ready_i(inv_ready_i), .inv_ack_i(inv_ack_i),
    .inv_rej_i(lg_inv_rej),
    .inv_alloc_o(lg_inv_alloc), .inv_gen_o(lg_inv_gen),
    .inv_bank_o(lg_inv_bank), .inv_addr_o(lg_inv_addr), .inv_len_o(lg_inv_len),
    .query_slot_i({CONTEXT_COUNT*(SLOT_AW+1){1'b0}}),
    .query_valid_o(), .query_alloc_o(), .query_owner_o(), .query_arena_gen_o(),
    .query_context_gen_o(), .query_profile_gen_o(), .query_base_o(), .query_size_o(),
    .dbg_held_bytes(), .dbg_bound_bytes(), .dbg_free_bytes(),
    .dbg_ctx_state(lg_dbg_ctx_state), .dbg_frame_state(lg_dbg_frame_state),
    .dbg_frame_live_mask(), .dbg_frame_shadow_mask(), .dbg_cres_valid(),
    .dbg_cres_start(lg_dbg_cres_start), .dbg_cres_size(lg_dbg_cres_size),
    .dbg_view_live_mask(), .dbg_view_invalid_mask(), .dbg_place_valid(), .dbg_place_start(),
    .dbg_arena_gen(lg_dbg_arena_gen), .dbg_frame_fault(), .dbg_invariant_error(lg_dbg_invariant_error)
  );

  terminal_store #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .TILE_ID(TILE_ID)
  ) terminals (
    .clk_i(clk), .rst_ni(rst_n),
    .issue_frozen_i(ep_issue_frozen && !(|authorized_start)),
    .reset_failure_i(ep_reset_failure), .reset_ref_i(ep_reset_ref),
    .cmd_valid_i(cmd_valid), .cmd_kind_i(cmd_kind), .cmd_owner_i(cmd_owner),
    .exec_drained_i(cmd_exec_drained), .no_old_inflight_i(cmd_no_old_inflight),
    .region_ended_i(cmd_region_ended), .local_reclaimed_i(cmd_local_reclaimed),
    .w4_closed_i(cmd_w4_closed), .finish_status_i(cmd_finish_status),
    .drain_evidence_seq_i(cmd_drain_seq), .first_fault_ref_i(cmd_fault_ref),
    .cmd_ready_o(ts_cmd_ready), .cmd_reject_o(ts_cmd_reject),
    .abort_valid_i(ts_abort_valid), .abort_owner_i(ts_abort_owner),
    .abort_status_i(ts_abort_status), .abort_ref_i(ts_abort_ref),
    .phase_valid_i(ts_phase_in_valid), .phase_owner_i(ts_phase_in_owner),
    .phase_direction_i(ts_phase_in_direction),
    .phase_seq_i({64{1'b0}}), .phase_ready_o(ts_phase_in_ready),
    .phase_valid_o(ts_phase_valid), .phase_o(ts_phase), .phase_ready_i(ts_phase_ready),
    .msg_valid_o(ts_msg_valid), .msg_o(ts_msg), .msg_ready_i(ts_msg_ready),
    .active_o(ts_active), .ready_pending_o(), .retire_sent_o(ts_retire_sent),
    .completion_pending_o(ts_completion_pending),
    .live_owner_o(ts_live_owner), .aborted_o(ts_aborted), .phase_pending_o(ts_phase_pending),
    .phase_probe_o(ts_phase_probe)
  );

  assign phase_probe_o = ts_phase_probe & {CONTEXT_COUNT{~ep_issue_frozen}};

  reset_endpoint #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .TILE_ID(TILE_ID)
  ) reset_ep (
    .clk_i(clk), .rst_ni(rst_n),
    .run_begin_i(dsp_run_begin),
    .run_generation_i(stage_word(CN_OFF_RUN_BEGIN_RUN_GENERATION)),
    .run_ready_o(ep_run_ready), .group_poisoned_i(group_poisoned_i),
    .issue_frozen_o(ep_issue_frozen), .reset_active_o(ep_reset_active),
    .reset_done_o(ep_reset_done), .reset_failure_o(ep_reset_failure), .reset_ref_o(ep_reset_ref),
    .req_valid_i(dsp_reset_req), .req_phase_i(ep_req_phase),
    .req_generation_i(stage_word(CN_OFF_RESET_PHASE_REQ_RUN_GENERATION)),
    .req_ready_o(ep_req_ready), .req_reject_o(ep_req_reject),
    .ack_valid_o(ep_ack_valid), .ack_phase_o(ep_ack_phase), .ack_generation_o(ep_ack_generation),
    .ack_marked_o(ep_ack_marked), .ack_mask_o(ep_ack_mask), .ack_ready_i(ep_ack_ready),
    .live_i(ts_active), .live_owner_i(ts_live_owner), .aborted_i(ts_aborted),
    .terminal_committed_i(ts_completion_pending), .reset_fault_ref_i(reset_fault_ref_i),
    .clear_ingress_valid_o(clear_ingress_valid_o), .clear_ingress_ready_i(clear_ingress_ready_i),
    .abort_valid_o(ep_abort_valid), .abort_owner_o(ep_abort_owner),
    .abort_status_o(ep_abort_status), .abort_ref_o(ep_abort_ref),
    .drain_evidence_i(ep_drain_evidence), .is_quiescent_snapshot_o(is_quiescent_snapshot_o),
    .mark_events_o(mark_events_o), .mark_count_i(mark_count_i),
    .invalidate_valid_o(invalidate_valid_o), .invalidate_ready_i(invalidate_ready_i),
    .refs_zero_i(refs_zero_i), .abandon_ready_i(abandon_ready_i), .abandon_events_o(abandon_events_o),
    .rebuild_valid_o(rebuild_valid_o), .rebuild_ready_i(rebuild_ready_i),
    .cancel_valid_i(dsp_cancel_port), .cancel_owner_i(dsp_cancel_owner),
    .cancel_ref_i({64{1'b0}}),
    .cancel_ready_o(ep_cancel_ready), .cancel_class_o(), .cancel_fault_o(cancel_fault_o),
    .stale_cancels_o(stale_cancels_o)
  );

  assign issue_frozen_o = ep_issue_frozen;
  assign reset_active_o = ep_reset_active;
  assign reset_done_o = ep_reset_done;
  assign reset_failure_o = ep_reset_failure;
  assign reset_ref_o = ep_reset_ref;
  assign owner_error_o = lg_dbg_invariant_error;
  assign proto_error_o = proto_error;
  assign proto_error_tix_o = proto_error_tix;
  assign silent_drop_o = silent_drop;
  assign ledger_busy_o = (lc_state != LC_IDLE);
  assign pool_version_o = pool_version;
  assign report_fire_o = report_fire_q;
  assign report_kind_o = report_kind_q;
  assign report_version_o = report_version_q;
  assign report_arena_o = report_arena_q;
  assign lg_inv_rej = inv_rej_i;
  assign ts_cmd_valid = cmd_valid;

`ifdef CN_CU_V4_EXEC
  assign reset_resume_fire_o =
      ep_ack_valid && ep_ack_ready && (ep_ack_phase == RP_RESUME) && !ep_reset_done;
  assign cu_v4_stale_retires_o = v4_stale_retires_q;

  function automatic logic tk_lu_alive(input int i);
    return (i >= 0 && i < TICKET_ENTRIES) &&
           (tk_state[i] == T_RUNNING) &&
           !tk_cancel[i] &&
           !ts_aborted[tk_slot[i]] &&
           !ep_issue_frozen &&
           !tk_drain_issued[i];
  endfunction

  wire lu_head_alive = lu_head_valid_q && tk_lu_alive(int'(lu_head_tix_q));
  wire lu_head_fire  = lu_head_alive && cu_v4_lu_ready_i;
  assign cu_v4_lu_valid_o = lu_head_alive;

  always_comb begin : v4_lu_outputs
    int h;
    h = int'(lu_head_tix_q);
    cu_v4_lu_schema_ver_o      = 64'd0;
    cu_v4_lu_launch_gen_o      = 64'd0;
    cu_v4_lu_root_launch_gen_o = 64'd0;
    cu_v4_lu_dispatch_ord_o    = 64'd0;
    cu_v4_lu_task_id_o         = 64'd0;
    cu_v4_lu_ctx_handle_o      = 64'd0;
    cu_v4_lu_tile_id_o         = 64'd0;
    cu_v4_lu_ctx_slot_o        = 64'd0;
    cu_v4_lu_ctx_gen_o         = 64'd0;
    cu_v4_lu_prog_epoch_o      = 64'd0;
    cu_v4_lu_frame_gen_o       = 64'd0;
    cu_v4_lu_phase_gen_o       = 64'd0;
    cu_v4_lu_ticket_key_o      = 64'd0;
    cu_v4_lu_release_seq_o     = 64'd0;
    cu_v4_lu_granted_pairs_o   = 64'd0;
    cu_v4_lu_released_pairs_o  = 64'd0;
    cu_v4_lu_released_terms_o  = 64'd0;
    if (lu_head_alive) begin
      cu_v4_lu_schema_ver_o      = 64'd1;
      cu_v4_lu_launch_gen_o      = tk_launch[h];
      cu_v4_lu_root_launch_gen_o = tk_root[h];
      cu_v4_lu_dispatch_ord_o    = tk_dispatch[h];
      cu_v4_lu_task_id_o         = tk_task[h];
      cu_v4_lu_ctx_handle_o      = tk_handle[h];
      cu_v4_lu_tile_id_o         = TILE_ID;
      cu_v4_lu_ctx_slot_o        = 64'(tk_slot[h]);
      cu_v4_lu_ctx_gen_o         = tk_gen[h];
      cu_v4_lu_prog_epoch_o      = ld_prog[tk_slot[h]][BIND_EPOCH_IDX];
      cu_v4_lu_frame_gen_o       = tk_arena[h];
      cu_v4_lu_phase_gen_o       = tk_lu_phase_gen[h];
      cu_v4_lu_ticket_key_o      = tk_final_txn[h];
      cu_v4_lu_release_seq_o     = tk_lu_release_seq[h];
      cu_v4_lu_granted_pairs_o   = 64'(tk_lu_pairs[h]);
      cu_v4_lu_released_pairs_o  = 64'(tk_lu_pairs[h]);
      cu_v4_lu_released_terms_o  = {61'd0, tk_lu_pairs[h], 1'b0};
    end
  end
`endif

  // ------------------------------------------------------------------
  // sequential core
  // ------------------------------------------------------------------
  assign t2g_ctrl_kind_o = ctrl_out_data.kind;
  assign t2g_evt_kind_o = evt_out_data.kind;
  assign t2g_evt_rpt_o = evt_out_data.rpt;
  always_ff @(posedge clk or negedge rst_n) begin : core
    int t;
    logic sent;
    if (!rst_n) begin
      st_valid[0] <= 1'b0;
      ctx_retired_o <= 1'b0;
      ctx_retired_slot_o <= '0;
      ctx_retired_generation_o <= '0;
      ctx_retired_arena_o <= '0;
      st_valid[1] <= 1'b0;
      st_words[0] <= '0;
      st_words[1] <= '0;
      st_frame[0] <= '0;
      st_frame[1] <= '0;
      for (int i = 0; i < TICKET_ENTRIES; i++) begin
        tk_state[i] <= T_FREE;
        tk_launch[i] <= '0;
        tk_root[i] <= '0;
        tk_dispatch[i] <= '0;
        tk_task[i] <= '0;
        tk_handle[i] <= '0;
        tk_plan_txn[i] <= '0;
        tk_hold_txn[i] <= '0;
        tk_final_txn[i] <= '0;
        tk_gen[i] <= '0;
        tk_pool_ver[i] <= '0;
        tk_profile_gen[i] <= '0;
        tk_reserved[i] <= '0;
        tk_stripe[i] <= '0;
        tk_arena[i] <= '0;
        tk_bind_count[i] <= '0;
        tk_req[i] <= L_NONE;
        tk_slot[i] <= '0;
        tk_version_stale[i] <= 1'b0;
        tk_rollback_req[i] <= 1'b0;
        tk_roll_fault_owed[i] <= 1'b0;
        tk_cancel[i] <= 1'b0;
        tk_abort_sent[i] <= 1'b0;
        tk_start_owed[i] <= 1'b0;
        tk_ret_intent[i] <= 1'b0;
        tk_drain_issued[i] <= 1'b0;
        tk_finish_issued[i] <= 1'b0;
        tk_retire_auth[i] <= 1'b0;
        tk_ts_retired[i] <= 1'b0;
        tk_reclaimed[i] <= 1'b0;
        tk_final_faulted[i] <= 1'b0;
`ifdef CN_CU_V4_EXEC
        tk_final_rpt_fired[i] <= 1'b0;
        tk_lu_pending[i] <= 1'b0;
        tk_lu_sent[i] <= 1'b0;
        tk_lu_phase_gen[i] <= 64'd0;
        tk_lu_release_seq[i] <= 64'd0;
        tk_lu_pairs[i] <= 2'd0;
`endif
      end
`ifdef CN_CU_V4_EXEC
      lu_head_valid_q <= 1'b0;
      lu_head_tix_q <= '0;
      lu_seq_ctr_q <= 64'd0;
`endif
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        ld_count[c] <= '0;
        ld_bind_err[c] <= 1'b0;
        ld_closed[c] <= 1'b0;
        slot_arena[c] <= '0;
        for (int k = 0; k < DESC_SLOTS; k++) ld_rec[c][k] <= '0;
        for (int w = 0; w < BIND_ID_W; w++) ld_prog[c][w] <= '0;
      end
      pool_version <= '0;
      drain_seq <= '0;
      hold_ctrl_valid <= 1'b0;
      hold_evt_valid <= 1'b0;
      hold_ctrl <= '0;
      hold_evt <= '0;
      phase_link_pending <= '0;
      terminal_link_pending <= 1'b0;
      reset_link_pending <= 1'b0;
      report_fire_q <= 1'b0;
      report_kind_q <= RPT_NONE;
      report_version_q <= '0;
      report_arena_q <= '0;
      lc_state <= LC_IDLE;
      lc_tix <= '0;
      lc_op <= L_NONE;
      lc_rec_idx <= '0;
      ph_ptr <= '0;
      ext_p_valid <= 1'b0;
      ext_p_owner <= '0;
      ext_p_status <= TS_DONE;
      ext_p_ref <= '0;
      proto_error <= 1'b0;
      proto_error_tix <= '0;
      silent_drop <= 1'b0;
`ifdef CN_CU_V4_EXEC
      v4_stale_retires_q <= 64'd0;
`endif
    end else begin
      // ---- inbound stage ----
      for (int ch = 0; ch < 2; ch++) begin
        if (g2t_valid_i[ch] && g2t_ready_o[ch]) begin
          st_valid[ch] <= 1'b1;
          st_frame[ch] <= g2t_frame[ch];
          st_words[ch] <= g2t_words_flat_i[ch*5 +: 5];
        end else if (st_valid[ch] && st_release[ch]) begin
          st_valid[ch] <= 1'b0;
        end
      end

      // ---- parked replies leave for the FIFOs ----
      if (own_ctrl_push) hold_ctrl_valid <= 1'b0;
      if (own_evt_push) hold_evt_valid <= 1'b0;

      // ---- the owners' invalidation stays inside the bank's geometry ----
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (lg_inv_valid[c])
          assert (64'(lg_inv_bank[c*(BANK_AW + 1) +: BANK_AW + 1]) < 64'(BANKS) &&
                  64'(lg_inv_addr[c*BYTE_AW +: BYTE_AW]) < 64'(c029_params_pkg::BANK_BYTES))
            else $error("C040A_ASSERT endpoint invalidation may not narrow an out-of-range value");
        if (lg_inv_rej[c]) begin
          proto_error <= 1'b1;
          $error("C040A_ASSERT endpoint bank rejected an Arena invalidation");
        end
      end

      // ---- one inbound owned frame consumed this cycle ----
      if (st_is_owned && st_release[0]) begin
`ifdef CN_CU_V4_EXEC
        if (v4_le_retire_drop) begin
          v4_stale_retires_q <= v4_stale_retires_q + 64'd1;
        end
`endif
        if (dsp_silent) silent_drop <= 1'b1;
        if (dsp_apply) begin
          t = dsp_t;
          if (dsp_new) begin
            tk_state[t] <= T_PLANNED;
            tk_launch[t] <= stage_word(CN_OFF_TASK_PLAN_LAUNCH_GENERATION);
            tk_root[t] <= stage_word(CN_OFF_TASK_PLAN_ROOT_LAUNCH_GENERATION);
            tk_dispatch[t] <= stage_word(CN_OFF_TASK_PLAN_DISPATCH_ORDINAL);
            tk_task[t] <= stage_word(CN_OFF_TASK_PLAN_TASK_ID);
            tk_handle[t] <= stage_word(CN_OFF_TASK_PLAN_CONTEXT_HANDLE);
            tk_plan_txn[t] <= stage_word(CN_OFF_TASK_PLAN_TXN_ID);
            tk_pool_ver[t] <= stage_word(CN_OFF_TASK_PLAN_POOL_VERSION);
            tk_version_stale[t] <= 1'b0;
            tk_rollback_req[t] <= 1'b0;
            tk_roll_fault_owed[t] <= 1'b0;
`ifdef CN_CU_V4_EXEC
            tk_final_rpt_fired[t] <= 1'b0;
            tk_lu_pending[t] <= 1'b0;
            tk_lu_sent[t] <= 1'b0;
            tk_lu_phase_gen[t] <= 64'd0;
            tk_lu_release_seq[t] <= 64'd0;
            tk_lu_pairs[t] <= 2'd0;
`endif
          end
          if (dsp_hold) begin
            tk_hold_txn[t] <= stage_word(CN_OFF_TASK_COMMIT_TXN_ID);
            tk_slot[t] <= CTX_AW'(stage_word(CN_OFF_TASK_COMMIT_CTX_SLOT));
            tk_gen[t] <= stage_word(CN_OFF_TASK_COMMIT_CTX_GENERATION);
            tk_reserved[t] <= stage_word(CN_OFF_TASK_COMMIT_L1_RESERVED_BYTES);
            tk_stripe[t] <= stage_word(CN_OFF_TASK_COMMIT_L1_STRIPE_BYTES);
            tk_version_stale[t] <= 1'b0;
            tk_rollback_req[t] <= 1'b0;
            tk_roll_fault_owed[t] <= 1'b0;
            tk_cancel[t] <= 1'b0;
            tk_abort_sent[t] <= 1'b0;
            tk_start_owed[t] <= 1'b0;
            tk_ret_intent[t] <= 1'b0;
            tk_drain_issued[t] <= 1'b0;
            tk_finish_issued[t] <= 1'b0;
            tk_retire_auth[t] <= 1'b0;
            tk_ts_retired[t] <= 1'b0;
            tk_reclaimed[t] <= 1'b0;
            tk_final_faulted[t] <= 1'b0;
            tk_arena[t] <= 64'd0;
            tk_bind_count[t] <= 64'd0;
`ifdef CN_CU_V4_EXEC
            tk_final_rpt_fired[t] <= 1'b0;
            tk_lu_pending[t] <= 1'b0;
            tk_lu_sent[t] <= 1'b0;
            tk_lu_phase_gen[t] <= 64'd0;
            tk_lu_release_seq[t] <= 64'd0;
            tk_lu_pairs[t] <= 2'd0;
`endif
          end
          if (dsp_state_wr) begin
            tk_state[t] <= dsp_state;
`ifdef CN_CU_V4_EXEC
            if (dsp_state == T_FREE) begin
              tk_final_rpt_fired[t] <= 1'b0;
              tk_lu_pending[t] <= 1'b0;
              tk_lu_sent[t] <= 1'b0;
              tk_lu_phase_gen[t] <= 64'd0;
              tk_lu_release_seq[t] <= 64'd0;
              tk_lu_pairs[t] <= 2'd0;
            end
`endif
          end
          if (dsp_req_wr) tk_req[t] <= dsp_req;
          if (dsp_version_stale) tk_version_stale[t] <= 1'b1;
          if (dsp_rollback) tk_rollback_req[t] <= 1'b1;
          if (dsp_cancel) tk_cancel[t] <= 1'b1;
          if (dsp_retire_auth) tk_retire_auth[t] <= 1'b1;
          if (dsp_final) tk_final_txn[t] <= stage_word(CN_OFF_TASK_COMMIT_FINAL_TXN_ID);
          if (dsp_desc_wr) begin
            ld_rec[dsp_slot][dsp_desc_idx] <= dsp_desc;
            ld_count[dsp_slot] <= ld_count[dsp_slot] + 1'b1;
          end
          if (dsp_bind_err) ld_bind_err[dsp_slot] <= 1'b1;
          if (dsp_bind_close) begin
            ld_closed[dsp_slot] <= 1'b1;
            for (int w = 0; w < BIND_ID_W; w++) ld_prog[dsp_slot][w] <= dsp_bind_prog[w];
            tk_bind_count[t] <= dsp_bind_count;
          end
          if (dsp_ctrl_rsp) begin
            hold_ctrl_valid <= 1'b1;
            hold_ctrl <= dsp_ctrl_entry;
          end
          if (dsp_evt_rsp) begin
            hold_evt_valid <= 1'b1;
            hold_evt <= dsp_evt_entry;
          end
        end
      end

      // ---- physical retirement fact (C041): the RETIRE consumed this cycle
      // was honored for its exact Task. One pulse with that Task's exact
      // slot / Context generation / Arena generation, the cycle after the
      // consuming edge; dsp_retire_auth is only ever set together with
      // st_release[0] inside the applied dispatch.
      ctx_retired_o <= 1'b0;
      if (st_is_owned && st_release[0] && dsp_retire_auth) begin
        ctx_retired_o <= 1'b1;
        ctx_retired_slot_o <= 64'(tk_slot[dsp_t]);
        ctx_retired_generation_o <= tk_gen[dsp_t];
        ctx_retired_arena_o <= tk_arena[dsp_t];
      end

      // ---- ledger reply: the owner's answer becomes the ACK and the report ----
      if (reply_fire) begin
        t = int'(lc_tix);
        if (int'(lg_rsp_ctx) != int'(tk_slot[t])) begin
          proto_error <= 1'b1;
          $error("C040A_ASSERT endpoint ledger answered for another Context");
        end
        case (lc_op)
          L_HOLD: begin
            if (lg_rsp_code == L_OK) begin
              tk_state[t] <= T_HELD;
              ld_count[tk_slot[t]] <= '0;
              ld_bind_err[tk_slot[t]] <= 1'b0;
              ld_closed[tk_slot[t]] <= 1'b0;
              pool_version <= pool_version + 64'd1;
              hold_ctrl_valid <= 1'b1;
              hold_ctrl <= mk_ack(tk_hold_txn[t], CN_MSG_TASK_COMMIT, OUT_HOLD_READY, 64'd0);
              hold_evt_valid <= 1'b1;
              hold_evt <= mk_report(64'(tk_slot[t]), tk_gen[t], pool_version + 64'd1,
                                    lg_rsp_arena_gen, RPT_HOLD);
              if (tk_rollback_req[t]) tk_req[t] <= L_COMPENSATE;
            end else if (tk_rollback_req[t]) begin
              // The hold never existed: the release is the answer itself.
              tk_state[t] <= T_FREE;
`ifdef CN_CU_V4_EXEC
              tk_final_rpt_fired[t] <= 1'b0;
              tk_lu_pending[t] <= 1'b0;
              tk_lu_sent[t] <= 1'b0;
              tk_lu_phase_gen[t] <= 64'd0;
              tk_lu_release_seq[t] <= 64'd0;
              tk_lu_pairs[t] <= 2'd0;
`endif
              hold_ctrl_valid <= 1'b1;
              hold_ctrl <= mk_ack(tk_plan_txn[t], CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0);
            end else begin
              tk_state[t] <= T_PLANNED;
              hold_ctrl_valid <= 1'b1;
              hold_ctrl <= mk_ack(tk_hold_txn[t], CN_MSG_TASK_COMMIT,
                                  hold_outcome(lg_rsp_code), hold_reason(lg_rsp_code));
            end
          end
          L_PREPARE: begin
            sent = (lg_rsp_code == L_OK);
            tk_state[t] <= sent ? T_BOUND : T_HELD;
            hold_ctrl_valid <= 1'b1;
            hold_ctrl <= mk_ack(tk_hold_txn[t], CN_MSG_TASK_BIND, sent ? OUT_ACCEPTED : OUT_FAULT, 64'd0);
            if (tk_rollback_req[t]) tk_req[t] <= L_COMPENSATE;
          end
          L_COMMIT: begin
            sent = (lg_rsp_code == L_OK);
            if (sent) begin
              tk_arena[t] <= lg_rsp_arena_gen;
              slot_arena[tk_slot[t]] <= lg_rsp_arena_gen;
              pool_version <= pool_version + 64'd1;
              tk_state[t] <= T_AUTHORIZED;
              hold_ctrl_valid <= 1'b1;
              hold_ctrl <= mk_final_accept(tk_final_txn[t], TIX_W'(t));
              hold_evt_valid <= 1'b1;
              hold_evt <= mk_report(64'(tk_slot[t]), tk_gen[t], pool_version + 64'd1,
                                    lg_rsp_arena_gen, RPT_FINAL);
`ifdef CN_CU_V4_EXEC
              hold_evt.tix <= TIX_W'(t);
`endif
            end else if (lg_dbg_ctx_state[tk_slot[t]*4 +: 2] == LC_BOUND) begin
              // The ledger took the irrevocable step and its Frame refused: the
              // Arena exists, the installation did not. Never success, never a
              // rollback; an owner invariant the bench must never reach.
              proto_error <= 1'b1;
              $error("C040A_ASSERT endpoint ledger COMMIT bound a Context the Frame refused");
              tk_final_faulted[t] <= 1'b1;
              tk_arena[t] <= lg_dbg_arena_gen;
              slot_arena[tk_slot[t]] <= lg_dbg_arena_gen;
              pool_version <= pool_version + 64'd1;
              tk_state[t] <= T_AUTHORIZED;
              hold_ctrl_valid <= 1'b1;
              hold_ctrl <= mk_ack(tk_final_txn[t], CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0);
              hold_evt_valid <= 1'b1;
              hold_evt <= mk_report(64'(tk_slot[t]), tk_gen[t], pool_version + 64'd1,
                                    lg_dbg_arena_gen, RPT_FINAL);
`ifdef CN_CU_V4_EXEC
              hold_evt.tix <= TIX_W'(t);
`endif
            end else begin
              // Refused before the irrevocable step: still pre-FINAL.
              tk_state[t] <= T_BOUND;
              hold_ctrl_valid <= 1'b1;
              hold_ctrl <= mk_ack(tk_final_txn[t], CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0);
            end
            if (tk_rollback_req[t]) tk_roll_fault_owed[t] <= 1'b1;
          end
          L_COMPENSATE: begin
            if (lg_rsp_code == L_COMPENSATED) begin
              pool_version <= pool_version + 64'd1;
              tk_state[t] <= T_FREE;
`ifdef CN_CU_V4_EXEC
              tk_final_rpt_fired[t] <= 1'b0;
              tk_lu_pending[t] <= 1'b0;
              tk_lu_sent[t] <= 1'b0;
              tk_lu_phase_gen[t] <= 64'd0;
              tk_lu_release_seq[t] <= 64'd0;
              tk_lu_pairs[t] <= 2'd0;
`endif
              hold_ctrl_valid <= 1'b1;
              hold_ctrl <= mk_ack(tk_hold_txn[t], CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0);
              hold_evt_valid <= 1'b1;
              hold_evt <= mk_report(64'(tk_slot[t]), tk_gen[t], pool_version + 64'd1,
                                    lg_rsp_arena_gen, RPT_ROLLBACK);
            end else begin
              // A refused release keeps every resource: reported, never faked.
              proto_error <= 1'b1;
              hold_ctrl_valid <= 1'b1;
              hold_ctrl <= mk_ack(tk_hold_txn[t], CN_MSG_TICKET_ROLLBACK, OUT_FAULT, 64'd0);
            end
          end
          L_RETIRE: begin
            if (lg_rsp_code == L_RETIRED) begin
              pool_version <= pool_version + 64'd1;
              tk_reclaimed[t] <= 1'b1;
            end else begin
              tk_req[t] <= L_RETIRE;   // evidence moved under the command: ask again
            end
          end
          default: begin
            // COMPLETION_ACK: the Context slot is free again only now.
            if (lg_rsp_code == L_OK) begin
              tk_state[t] <= T_FREE;
`ifdef CN_CU_V4_EXEC
              tk_final_rpt_fired[t] <= 1'b0;
              tk_lu_pending[t] <= 1'b0;
              tk_lu_sent[t] <= 1'b0;
              tk_lu_phase_gen[t] <= 64'd0;
              tk_lu_release_seq[t] <= 64'd0;
              tk_lu_pairs[t] <= 2'd0;
`endif
            end else tk_req[t] <= L_COMPLETION_ACK;
          end
        endcase
      end

      // ---- deferred answer: a rollback that raced an in-flight FINAL ----
      if (!hold_ctrl_valid && !reply_fire && !dsp_ctrl_push) begin
        sent = 1'b0;
        for (int i = 0; i < TICKET_ENTRIES; i++) begin
          if (!sent && tk_roll_fault_owed[i]) begin
            sent = 1'b1;
            tk_roll_fault_owed[i] <= 1'b0;
            hold_ctrl_valid <= 1'b1;
            hold_ctrl <= mk_ack(tk_hold_txn[i], CN_MSG_TICKET_ROLLBACK, OUT_FAULT, 64'd0);
          end
        end
      end

      // ---- helper TASK_RET: this endpoint is the one pending STOP owner ----
      if (task_ret_valid_i && ret_match && !tk_ret_intent[int'(ret_tix)])
        tk_ret_intent[int'(ret_tix)] <= 1'b1;
      // ---- terminal store command accepted this cycle ----
      if (cmd_valid && ts_cmd_ready && ts_cmd_reject) begin
        proto_error <= 1'b1;
        $error("C040A_ASSERT endpoint issued a terminal command the store refused");
        proto_error_tix <= cmd_tix;
      end
      if (cmd_valid && ts_cmd_ready && !ts_cmd_reject) begin
        t = int'(cmd_tix);
        case (cmd_kind)
          CMD_START: begin
            tk_state[t] <= T_RUNNING;
            tk_start_owed[t] <= 1'b0;
          end
          CMD_DRAIN: begin
            drain_seq <= drain_seq + 64'd1;
            tk_drain_issued[t] <= 1'b1;
          end
          // Authority recorded by the terminal owner: now the real Arena /
          // view invalidation, taken by the ledger once its own drain
          // handshake and view closure hold.
          CMD_RETIRE: begin
            tk_ts_retired[t] <= 1'b1;
            tk_req[t] <= L_RETIRE;
          end
          CMD_FINISH: tk_finish_issued[t] <= 1'b1;
        endcase
      end

      // ---- link fires: the only place a queued frame has a side effect ----
      if (ctrl_out_fire) begin
        t = int'(ctrl_out_data.tix);
        if (ctrl_out_data.kind == K_FINAL_ACCEPT) tk_start_owed[t] <= 1'b1;
        if (ctrl_out_data.kind == K_COMPLETION) tk_req[t] <= L_COMPLETION_ACK;
      end
      if (phase_fire) phase_link_pending <= 1'b1;
      if (ts_phase_ready) phase_link_pending <= 1'b0;
      if (term_msg_fire) terminal_link_pending <= 1'b1;
      if (ts_msg_ready) terminal_link_pending <= 1'b0;
      if (ack_fire) reset_link_pending <= 1'b1;
      if (ep_ack_ready) reset_link_pending <= 1'b0;
      report_fire_q <= 1'b0;
      if (evt_out_fire && evt_out_data.kind == K_REPORT) begin
        report_fire_q <= 1'b1;
        report_kind_q <= evt_out_data.rpt;
        report_version_q <= fw(evt_out_data.frame, CN_HEADER_WORDS + CN_OFF_RESOURCE_UPDATE_VERSION);
        report_arena_q <= fw(evt_out_data.frame, CN_HEADER_WORDS + CN_OFF_RESOURCE_UPDATE_ARENA_ALLOC_GEN);
`ifdef CN_CU_V4_EXEC
        if (evt_out_data.rpt == RPT_FINAL) begin
          automatic int ft;
          automatic word_t rpt_gen;
          automatic word_t rpt_arena;
          ft = int'(evt_out_data.tix);
          rpt_gen = fw(evt_out_data.frame, CN_HEADER_WORDS + CN_OFF_RESOURCE_UPDATE_CTX_GENERATION);
          rpt_arena = fw(evt_out_data.frame, CN_HEADER_WORDS + CN_OFF_RESOURCE_UPDATE_ARENA_ALLOC_GEN);
          if (ft < TICKET_ENTRIES &&
              (tk_state[ft] == T_AUTHORIZED || tk_state[ft] == T_RUNNING) &&
              tk_gen[ft] == rpt_gen && tk_arena[ft] == rpt_arena) begin
            tk_final_rpt_fired[ft] <= 1'b1;
          end
        end
`endif
      end
`ifdef CN_CU_V4_EXEC
      // ---- V4-15 MATRIX_LAST_USE receipt capture, locked head, and per-ticket cleanup ----
      begin
        automatic word_t next_lu_seq;
        automatic logic picked_head;
        next_lu_seq = lu_seq_ctr_q;
        picked_head = 1'b0;
        for (int i = 0; i < TICKET_ENTRIES; i++) begin
          if (tk_state[i] == T_FREE) begin
            tk_final_rpt_fired[i] <= 1'b0;
            tk_lu_pending[i] <= 1'b0;
            tk_lu_sent[i] <= 1'b0;
            tk_lu_phase_gen[i] <= 64'd0;
            tk_lu_release_seq[i] <= 64'd0;
            tk_lu_pairs[i] <= 2'd0;
          end else if (!tk_lu_alive(i)) begin
            tk_lu_pending[i] <= 1'b0;
          end
        end
        for (int c = 0; c < CONTEXT_COUNT; c++) begin
          if (cu_v4_lu_fire_i[c] && (cu_v4_lu_pairs_i[c] != 2'd0)) begin
            automatic logic matched_c;
            matched_c = 1'b0;
            for (int i = 0; i < TICKET_ENTRIES; i++) begin
              if (!matched_c && tk_lu_alive(i) && (int'(tk_slot[i]) == c) &&
                  !tk_lu_pending[i] && !tk_lu_sent[i]) begin
                matched_c = 1'b1;
                next_lu_seq = next_lu_seq + 64'd1;
                tk_lu_pending[i] <= 1'b1;
                tk_lu_phase_gen[i] <= cu_v4_lu_phase_gen_i[c];
                tk_lu_release_seq[i] <= next_lu_seq;
                tk_lu_pairs[i] <= cu_v4_lu_pairs_i[c];
              end
            end
          end
        end
        lu_seq_ctr_q <= next_lu_seq;
        if (lu_head_valid_q) begin
          if (lu_head_fire) begin
            tk_lu_pending[int'(lu_head_tix_q)] <= 1'b0;
            tk_lu_sent[int'(lu_head_tix_q)] <= 1'b1;
            lu_head_valid_q <= 1'b0;
          end else if (!tk_lu_alive(int'(lu_head_tix_q))) begin
            tk_lu_pending[int'(lu_head_tix_q)] <= 1'b0;
            lu_head_valid_q <= 1'b0;
          end
        end else begin
          for (int i = 0; i < TICKET_ENTRIES; i++) begin
            if (!picked_head && tk_lu_pending[i] && tk_lu_alive(i) && tk_final_rpt_fired[i]) begin
              picked_head = 1'b1;
              lu_head_valid_q <= 1'b1;
              lu_head_tix_q <= TIX_W'(i);
            end
          end
        end
      end
`endif
      if (ph_pick)
        ph_ptr <= (ph_sel == CTX_AW'(CONTEXT_COUNT - 1)) ? '0 : ph_sel + CTX_AW'(1);

      // ---- abort writer turns ----
      if (own_abort_present) tk_abort_sent[int'(own_abort_tix)] <= 1'b1;
      if (ext_present) ext_p_valid <= 1'b0;
      if (fault_abort_valid_i && fault_abort_ready_o) begin
        ext_p_valid <= 1'b1;
        ext_p_owner <= fault_abort_owner_i;
        ext_p_status <= fault_abort_status_i;
        ext_p_ref <= fault_abort_ref_i;
      end

      // ---- ledger client ----
      case (lc_state)
        LC_IDLE: begin
          t = -1;
          for (int i = 0; i < TICKET_ENTRIES; i++) begin
            if (tk_req[i] != L_NONE &&
                !((tk_req[i] == L_RETIRE) && !lg_retire_ready[tk_slot[i]]) &&
                (t < 0 || (tk_req[i] == L_COMPLETION_ACK && tk_req[t] != L_COMPLETION_ACK))) t = i;
          end
          if (t >= 0) begin
            lc_tix <= TIX_W'(t);
            lc_op <= tk_req[t];
            lc_state <= LC_CMD;
          end
        end
        LC_CMD: begin
          if (lg_cmd_ready) begin
            tk_req[int'(lc_tix)] <= L_NONE;
            if (lc_op == L_HOLD) tk_profile_gen[int'(lc_tix)] <= profile_generation_i;
            lc_rec_idx <= '0;
            lc_state <= (lc_rec_count != 0) ? LC_REC : LC_WAIT;
          end
        end
        LC_REC: begin
          if (lg_rec_ready) begin
            if (lc_rec_idx + 1 == lc_rec_count) lc_state <= LC_WAIT;
            lc_rec_idx <= lc_rec_idx + 1;
          end
        end
        default: begin end   // LC_WAIT: the owner's reply closes the command.
      endcase
      // HOLD may reject the command before requesting any records (for
      // example, a stale generation). Such a reply ends LC_REC too.
      if (reply_fire) lc_state <= LC_IDLE;
    end
  end
endmodule
