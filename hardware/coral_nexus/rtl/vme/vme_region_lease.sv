// vme_region_lease.sv — C044 (W3-03) VME region lease FSM with E1 pre-queue
// request/park and E2 RvvFrontEnd accepted-beat atomic consume.
//
// Normative authorities:
//   * protocol/w3_vme_decl_abi_v1.{md,json} (C012 / C020 sealed contract)
//   * protocol/generated/cn_offsets.svh     (C017 ABI 64-bit transport widths)
//   * design/coral_nexus_tile/implementation/W3_RVV_VME_Plan.md §7, §16, App B.4
//   * design/coral_nexus_tile/execution/G3_compute.md C044
//
// Key invariants enforced in hardware:
//   1. Two-event separation (E1 != E2, MAT-12 / MAT-20):
//      - E1 (pre-queue W2 dispatch head): inspects pending_q[c] read-only (never
//        consumes). If an instance is free (and no older waiter / same-cycle
//        release), grants immediately on that beat (PHASE_GRANTED). Otherwise
//        registers Context c's sole waiter record (requires_accepted=false) and
//        returns PARKED so the head never enters the shared RVV queue (no HOL).
//      - E2 (RvvFrontEnd inst_accepted beat): the UNIQUE consume point of
//        pending_q[c]. Stall keeps pending_q[c] ARMED (U2/U4).
//   2. Per-Context waiter table: 1 dedicated entry per Context (sole writer =
//      this module), strict arrival-order old-FIFO dequeue (no starvation, no
//      reordering).
//   3. N-dimensional instance table (busy/owner/owner_gen/region_id/last_grant)
//      with fixed RR free-instance selection (degenerates to 0 for N=1; N=1 is
//      the C044/D-29 verified delivery configuration).
//   4. Ordered release & event-driven wake (MAT-12 / MAT-15 / U6):
//      - state_free recycles state ONLY; never releases the instance or wakes.
//      - Only a reliably stored W6 region_done (w6_region_done_ack_i) releases
//        the instance on the success path.
//      - Same-cycle release-before-grant (wake_coalesce): an instance freed on
//        cycle T becomes available on cycle T+1, where oldest FIFO waiter wins
//        and receives a 1-cycle event-driven wake_pulse_o (no tick polling).
//   5. Separate cleanup paths (redirect != cancel/fault):
//      - Ordinary redirect clears pending (U5), cancels parked waiter to IDLE,
//        or settles an unaccepted grant (releasing instance, returning to IDLE).
//      - Task cancel / fault NEVER resumes execution and NEVER publishes a
//        success region_done. A parked cancel removes the waiter and enters
//        PHASE_FAILED. A grant/active/end-drain cancel retains its drain record
//        (old owner/generation/region_id/inst) in PHASE_CANCEL_DRAIN until all
//        accepted ops settle/isolate AND W6 reliably acknowledges the unique
//        failure terminal (w6_fail_term_ack_i), only then releasing the instance
//        and transitioning to PHASE_FAILED.
//      - Context slot reuse (ctx_advance_gen_i) is refused while obligations or
//        instance ownership remain open (cannot clear generation instead of
//        settling).
`timescale 1ns/1ps

package vme_region_pkg;
  // Declaration kinds (matches w3_vme_decl_abi_v1.json)
  localparam logic [2:0] DECL_NONE           = 3'd0;
  localparam logic [2:0] DECL_REGION_START   = 3'd1;
  localparam logic [2:0] DECL_REGION_END     = 3'd2;
  localparam logic [2:0] DECL_CHAIN_FIRST    = 3'd3;
  localparam logic [2:0] DECL_CHAIN_CONTINUE = 3'd4;
  localparam logic [2:0] DECL_CHAIN_FINAL    = 3'd5;

  // Per-Context region lease phases
  localparam logic [2:0] PHASE_IDLE          = 3'd0;
  localparam logic [2:0] PHASE_PARKED        = 3'd1;
  localparam logic [2:0] PHASE_GRANTED       = 3'd2; // lease granted at E1/wake, awaiting E2 accept
  localparam logic [2:0] PHASE_ACTIVE        = 3'd3; // target accepted at E2, region open
  localparam logic [2:0] PHASE_END_DRAIN     = 3'd4; // END accepted, draining -> state_free -> region_done
  localparam logic [2:0] PHASE_REGION_DONE   = 3'd5; // reliable W6 region_done acked; lease released
  localparam logic [2:0] PHASE_CANCEL_DRAIN  = 3'd6; // cancel/fault: draining obligations -> W6 fail terminal
  localparam logic [2:0] PHASE_FAILED        = 3'd7; // unique fail-stop terminal (never resumes)

  // Coded protocol fault IDs (subset of w3_vme_decl_abi_v1.json 24 faults)
  localparam logic [4:0] FLT_NONE                        = 5'd0;
  localparam logic [4:0] FLT_ARMED_CONFLICT              = 5'd1;  // F2 / A1
  localparam logic [4:0] FLT_NESTED_START                = 5'd2;  // F2
  localparam logic [4:0] FLT_UNKNOWN_KIND                = 5'd3;  // F6
  localparam logic [4:0] FLT_TOUCH_WITHOUT_BINDING       = 5'd4;  // F1
  localparam logic [4:0] FLT_TOUCH_AFTER_END             = 5'd5;  // F3
  localparam logic [4:0] FLT_EXIT_WITHOUT_END            = 5'd6;  // F4
  localparam logic [4:0] FLT_EXIT_BEFORE_REGION_DONE     = 5'd7;  // F4
  localparam logic [4:0] FLT_STALE_GENERATION            = 5'd8;  // F5
  localparam logic [4:0] FLT_CONSUME_WITHOUT_PENDING     = 5'd9;  // F6
  localparam logic [4:0] FLT_ACCEPTED_WHILE_PARKED       = 5'd10; // F5
  localparam logic [4:0] FLT_ACCEPTED_WITHOUT_GRANT      = 5'd11; // F5
  localparam logic [4:0] FLT_SETTLE_WITHOUT_ACCEPT       = 5'd12; // F5
  localparam logic [4:0] FLT_STATE_FREE_BEFORE_END       = 5'd13; // F3
  localparam logic [4:0] FLT_STATE_FREE_WITH_OUTSTANDING = 5'd14; // F3
  localparam logic [4:0] FLT_REGION_DONE_BEFORE_END      = 5'd15; // F3
  localparam logic [4:0] FLT_REGION_DONE_WITH_OUTSTANDING= 5'd16; // F3
  localparam logic [4:0] FLT_REGION_DONE_BEFORE_SFREE    = 5'd17; // F3
  localparam logic [4:0] FLT_CANCEL_OR_EXT_FAULT         = 5'd18; // cancel/external fault
endpackage

module vme_region_lease
  import vme_region_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT   = 2,
  parameter int unsigned INSTANCES       = 1,
  parameter int unsigned CTX_BITS        = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  parameter int unsigned INST_BITS       = (INSTANCES <= 1) ? 1 : $clog2(INSTANCES),
  parameter int unsigned GEN_BITS        = 64,
  parameter int unsigned OP_SEQ_BITS     = 64,
  parameter int unsigned REGION_ID_BITS  = 64,
  parameter int unsigned MODE_SNAP_BITS  = 64,
  parameter int unsigned TICK_BITS       = 64,
  parameter int unsigned CHAIN_ID_BITS   = 8,
  parameter int unsigned MAX_OUTSTANDING = 64,
  parameter int unsigned OUT_BITS        = $clog2(MAX_OUTSTANDING + 1),
  parameter int unsigned COUNTER_BITS    = 32
) (
  input  logic                                               clk_i,
  input  logic                                               rst_ni,

  // Per-Context identity & lifecycle
  input  logic [CONTEXT_COUNT-1:0][GEN_BITS-1:0]             ctx_gen_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_advance_gen_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_redirect_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_cancel_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_fault_i,

  // Software declaration CSR writes (U1: never triggers E1 or binds instance)
  input  logic [CONTEXT_COUNT-1:0]                           decl_wr_valid_i,
  input  logic [CONTEXT_COUNT-1:0][2:0]                      decl_wr_kind_i,
  input  logic [CONTEXT_COUNT-1:0][CHAIN_ID_BITS-1:0]        decl_wr_chain_id_i,

  // Explicit REGION_END acceptance (non-binding END instruction; does not release)
  input  logic [CONTEXT_COUNT-1:0]                           end_accept_i,

  // E1: W2 dispatch gate pre-queue head request (NOT yet in shared RVV queue)
  input  logic [CONTEXT_COUNT-1:0]                           e1_req_valid_i,
  input  logic [CONTEXT_COUNT-1:0][OP_SEQ_BITS-1:0]          e1_head_op_seq_i,
  input  logic [CONTEXT_COUNT-1:0][MODE_SNAP_BITS-1:0]       e1_mode_snapshot_i,
  output logic [CONTEXT_COUNT-1:0]                           e1_grant_o,
  output logic [CONTEXT_COUNT-1:0]                           e1_park_o,
  output logic [CONTEXT_COUNT-1:0]                           e1_allow_o,
  output logic [CONTEXT_COUNT-1:0][INST_BITS-1:0]            e1_grant_inst_o,
  output logic [CONTEXT_COUNT-1:0][REGION_ID_BITS-1:0]       e1_grant_region_id_o,

  // E2: RvvFrontEnd accepted-beat consume (UNIQUE pending consume point)
  input  logic [CONTEXT_COUNT-1:0]                           e2_accept_valid_i,
  input  logic [CONTEXT_COUNT-1:0][2:0]                      e2_accept_count_i,

  // Backend op settlement (real VME/LSU retirement or cancel isolation)
  input  logic [CONTEXT_COUNT-1:0]                           op_settle_valid_i,
  input  logic [CONTEXT_COUNT-1:0][2:0]                      op_settle_count_i,

  // Ordered release signals: state_free -> region_done -> W6 ack -> wake
  input  logic [CONTEXT_COUNT-1:0]                           state_free_i,
  input  logic [CONTEXT_COUNT-1:0]                           region_done_req_i,

  // Reliable W6 terminal handshakes (W6 event_table is sole writer)
  output logic [CONTEXT_COUNT-1:0]                           w6_region_done_valid_o,
  output logic [CONTEXT_COUNT-1:0][REGION_ID_BITS-1:0]       w6_region_done_id_o,
  output logic [CONTEXT_COUNT-1:0][GEN_BITS-1:0]             w6_region_done_gen_o,
  input  logic [CONTEXT_COUNT-1:0]                           w6_region_done_ack_i,

  output logic [CONTEXT_COUNT-1:0]                           w6_fail_term_valid_o,
  output logic [CONTEXT_COUNT-1:0][REGION_ID_BITS-1:0]       w6_fail_term_id_o,
  output logic [CONTEXT_COUNT-1:0][GEN_BITS-1:0]             w6_fail_term_gen_o,
  output logic [CONTEXT_COUNT-1:0][4:0]                      w6_fail_term_code_o,
  input  logic [CONTEXT_COUNT-1:0]                           w6_fail_term_ack_i,

  // W2 Scheduler read-only projections & event-driven wake (U6)
  output logic [CONTEXT_COUNT-1:0]                           region_busy_o,
  output logic [CONTEXT_COUNT-1:0]                           region_ended_o,
  output logic [CONTEXT_COUNT-1:0]                           wake_pulse_o,
  output logic [CONTEXT_COUNT-1:0][INST_BITS-1:0]            wake_inst_o,
  output logic [CONTEXT_COUNT-1:0][REGION_ID_BITS-1:0]       wake_region_id_o,

  // Lifecycle, reuse guards & fault reporting
  output logic [CONTEXT_COUNT-1:0]                           obligations_closed_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_reusable_o,
  output logic [CONTEXT_COUNT-1:0]                           reuse_blocked_o,
  output logic [CONTEXT_COUNT-1:0]                           fault_valid_o,
  output logic [CONTEXT_COUNT-1:0][4:0]                      fault_code_o,

  // Read-only state projections
  output logic [CONTEXT_COUNT-1:0][2:0]                      phase_o,
  output logic [CONTEXT_COUNT-1:0]                           pending_valid_o,
  output logic [CONTEXT_COUNT-1:0][2:0]                      pending_kind_o,
  output logic [CONTEXT_COUNT-1:0][OUT_BITS-1:0]             accepted_unsettled_o,
  output logic [CONTEXT_COUNT-1:0][REGION_ID_BITS-1:0]       ctx_region_id_o,
  output logic [CONTEXT_COUNT-1:0]                           state_free_seen_o,
  output logic [CONTEXT_COUNT-1:0]                           drain_record_active_o,
  output logic [CONTEXT_COUNT-1:0][GEN_BITS-1:0]             drain_record_gen_o,

  // Waiter table read-only projections (1 dedicated entry per Context)
  output logic [CONTEXT_COUNT-1:0]                           waiter_bitmap_o,
  output logic [$clog2(CONTEXT_COUNT+1)-1:0]                 waiter_count_o,
  output logic [CONTEXT_COUNT-1:0][TICK_BITS-1:0]            waiter_req_tick_o,
  output logic [CONTEXT_COUNT-1:0][OP_SEQ_BITS-1:0]          waiter_head_seq_o,
  output logic [CONTEXT_COUNT-1:0][MODE_SNAP_BITS-1:0]       waiter_mode_snap_o,
  output logic [CONTEXT_COUNT-1:0][GEN_BITS-1:0]             waiter_gen_o,

  // N-dimensional instance table read-only projections
  output logic [INSTANCES-1:0]                               inst_busy_o,
  output logic [INSTANCES-1:0][CTX_BITS-1:0]                 inst_owner_o,
  output logic [INSTANCES-1:0][GEN_BITS-1:0]                 inst_owner_gen_o,
  output logic [INSTANCES-1:0][REGION_ID_BITS-1:0]           inst_region_id_o,
  output logic [INSTANCES-1:0][TICK_BITS-1:0]                inst_last_grant_o,

  // A7 PMU counters (OBS-07/09/10, exported for C054)
  output logic [COUNTER_BITS-1:0]                            pmu_grant_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_park_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_wake_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_state_free_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_region_done_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_fail_term_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_fault_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_consume_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_redirect_clear_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_grant_settled_cnt_o
);

  localparam int unsigned WCNT_BITS = $clog2(CONTEXT_COUNT + 1);

  // ---------------------------------------------------------------------------
  // Internal state records
  // ---------------------------------------------------------------------------
  typedef struct packed {
    logic                      valid;
    logic [2:0]                kind;
    logic [CHAIN_ID_BITS-1:0]  chain_id;
    logic [GEN_BITS-1:0]       generation;
  } pending_decl_t;

  typedef struct packed {
    logic                      valid;
    logic [CTX_BITS-1:0]       ctx_id;
    logic [REGION_ID_BITS-1:0] region_id;
    logic [TICK_BITS-1:0]      requested_at_tick;
    logic [OP_SEQ_BITS-1:0]    head_inst_seq;
    logic [MODE_SNAP_BITS-1:0] mode_snapshot;
    logic [GEN_BITS-1:0]       generation;
  } waiter_rec_t;

  typedef struct packed {
    logic                      busy;
    logic [CTX_BITS-1:0]       owner;
    logic [GEN_BITS-1:0]       owner_gen;
    logic [REGION_ID_BITS-1:0] region_id;
    logic [TICK_BITS-1:0]      last_grant_tick;
  } inst_rec_t;

  // Monotonic tick & region_id allocator
  logic [TICK_BITS-1:0]      tick_q;
  logic [REGION_ID_BITS-1:0] next_region_id_q;

  // Per-Context state
  logic [2:0]                phase_q            [CONTEXT_COUNT];
  pending_decl_t             pending_q          [CONTEXT_COUNT];
  waiter_rec_t               waiter_q           [CONTEXT_COUNT];
  logic [OUT_BITS-1:0]       accepted_unsettled_q [CONTEXT_COUNT];
  logic [REGION_ID_BITS-1:0] ctx_region_id_q    [CONTEXT_COUNT];
  logic [INST_BITS-1:0]      ctx_inst_id_q      [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0]  ctx_holds_inst_q;
  logic [CONTEXT_COUNT-1:0]  end_declared_q;
  logic [CONTEXT_COUNT-1:0]  state_free_seen_q;
  logic [CONTEXT_COUNT-1:0]  rdone_req_pending_q;
  logic [CONTEXT_COUNT-1:0]  drain_active_q;
  logic [GEN_BITS-1:0]       drain_gen_q        [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0]  fault_sticky_q;
  logic [4:0]                fault_code_q       [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0]  reuse_blocked_q;

  // Arrival-order old-FIFO of waiting Context indices (depth = CONTEXT_COUNT)
  logic [CTX_BITS-1:0]       waiter_fifo_q      [CONTEXT_COUNT];
  logic [WCNT_BITS-1:0]      waiter_cnt_q;

  // N-dimensional instance table + fixed RR pointer for free-instance select
  inst_rec_t                 inst_tbl_q         [INSTANCES];
  logic [INST_BITS-1:0]      inst_rr_ptr_q;
  logic [CTX_BITS-1:0]       e1_tie_rr_q;

  // Registered 1-cycle event-driven wake outputs
  logic [CONTEXT_COUNT-1:0]  wake_pulse_q;
  logic [INST_BITS-1:0]      wake_inst_q        [CONTEXT_COUNT];
  logic [REGION_ID_BITS-1:0] wake_region_id_q   [CONTEXT_COUNT];

  // A7 PMU counters
  logic [COUNTER_BITS-1:0]   pmu_grant_cnt_q;
  logic [COUNTER_BITS-1:0]   pmu_park_cnt_q;
  logic [COUNTER_BITS-1:0]   pmu_wake_cnt_q;
  logic [COUNTER_BITS-1:0]   pmu_state_free_cnt_q;
  logic [COUNTER_BITS-1:0]   pmu_region_done_cnt_q;
  logic [COUNTER_BITS-1:0]   pmu_fail_term_cnt_q;
  logic [COUNTER_BITS-1:0]   pmu_fault_cnt_q;
  logic [COUNTER_BITS-1:0]   pmu_consume_cnt_q;
  logic [COUNTER_BITS-1:0]   pmu_redirect_clear_cnt_q;
  logic [COUNTER_BITS-1:0]   pmu_grant_settled_cnt_q;

  // ---------------------------------------------------------------------------
  // Helper: saturating increment for A7 PMU counters
  // ---------------------------------------------------------------------------
  function automatic logic [COUNTER_BITS-1:0] sat_add(
    input logic [COUNTER_BITS-1:0] cur,
    input logic [COUNTER_BITS-1:0] delta
  );
    logic [COUNTER_BITS:0] sum;
    sum = {1'b0, cur} + {1'b0, delta};
    return sum[COUNTER_BITS] ? {COUNTER_BITS{1'b1}} : sum[COUNTER_BITS-1:0];
  endfunction

  // ---------------------------------------------------------------------------
  // Registered W6 handshake outputs (zero combinational loop with W6 acks)
  // ---------------------------------------------------------------------------
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      w6_region_done_valid_o[c] = (phase_q[c] == PHASE_END_DRAIN) && rdone_req_pending_q[c];
      w6_region_done_id_o[c]    = ctx_region_id_q[c];
      w6_region_done_gen_o[c]   = ctx_gen_i[c];

      // Failure terminal emitted ONLY in PHASE_CANCEL_DRAIN once all accepted
      // ops have settled/isolated; NEVER asserts w6_region_done_valid_o!
      w6_fail_term_valid_o[c]   = (phase_q[c] == PHASE_CANCEL_DRAIN) &&
                                  (accepted_unsettled_q[c] == '0);
      w6_fail_term_id_o[c]      = ctx_region_id_q[c];
      w6_fail_term_gen_o[c]     = drain_gen_q[c];
      w6_fail_term_code_o[c]    = fault_code_q[c];

      obligations_closed_o[c]   = (accepted_unsettled_q[c] == '0) &&
                                  !ctx_holds_inst_q[c] &&
                                  !waiter_q[c].valid &&
                                  !rdone_req_pending_q[c] &&
                                  !drain_active_q[c] &&
                                  ((phase_q[c] == PHASE_IDLE) ||
                                   (phase_q[c] == PHASE_REGION_DONE) ||
                                   (phase_q[c] == PHASE_FAILED));
      ctx_reusable_o[c]         = obligations_closed_o[c];

      region_busy_o[c]          = (phase_q[c] == PHASE_PARKED) ||
                                  (phase_q[c] == PHASE_CANCEL_DRAIN) ||
                                  (phase_q[c] == PHASE_FAILED);
      region_ended_o[c]         = obligations_closed_o[c];

      wake_pulse_o[c]           = wake_pulse_q[c];
      wake_inst_o[c]            = wake_inst_q[c];
      wake_region_id_o[c]       = wake_region_id_q[c];

      phase_o[c]                = phase_q[c];
      pending_valid_o[c]        = pending_q[c].valid;
      pending_kind_o[c]         = pending_q[c].kind;
      accepted_unsettled_o[c]   = accepted_unsettled_q[c];
      ctx_region_id_o[c]        = ctx_region_id_q[c];
      state_free_seen_o[c]      = state_free_seen_q[c];
      drain_record_active_o[c]  = drain_active_q[c];
      drain_record_gen_o[c]     = drain_gen_q[c];

      waiter_bitmap_o[c]        = waiter_q[c].valid;
      waiter_req_tick_o[c]      = waiter_q[c].requested_at_tick;
      waiter_head_seq_o[c]      = waiter_q[c].head_inst_seq;
      waiter_mode_snap_o[c]     = waiter_q[c].mode_snapshot;
      waiter_gen_o[c]           = waiter_q[c].generation;

      fault_valid_o[c]          = fault_sticky_q[c];
      fault_code_o[c]           = fault_code_q[c];
      reuse_blocked_o[c]        = reuse_blocked_q[c];
    end
    waiter_count_o = waiter_cnt_q;

    for (int k = 0; k < INSTANCES; k++) begin
      inst_busy_o[k]       = inst_tbl_q[k].busy;
      inst_owner_o[k]      = inst_tbl_q[k].owner;
      inst_owner_gen_o[k]  = inst_tbl_q[k].owner_gen;
      inst_region_id_o[k]  = inst_tbl_q[k].region_id;
      inst_last_grant_o[k] = inst_tbl_q[k].last_grant_tick;
    end

    pmu_grant_cnt_o          = pmu_grant_cnt_q;
    pmu_park_cnt_o           = pmu_park_cnt_q;
    pmu_wake_cnt_o           = pmu_wake_cnt_q;
    pmu_state_free_cnt_o     = pmu_state_free_cnt_q;
    pmu_region_done_cnt_o    = pmu_region_done_cnt_q;
    pmu_fail_term_cnt_o      = pmu_fail_term_cnt_q;
    pmu_fault_cnt_o          = pmu_fault_cnt_q;
    pmu_consume_cnt_o        = pmu_consume_cnt_q;
    pmu_redirect_clear_cnt_o = pmu_redirect_clear_cnt_q;
    pmu_grant_settled_cnt_o  = pmu_grant_settled_cnt_q;
  end

  // ---------------------------------------------------------------------------
  // Next-state combinational evaluation
  // ---------------------------------------------------------------------------
  logic [2:0]                phase_d            [CONTEXT_COUNT];
  pending_decl_t             pending_d          [CONTEXT_COUNT];
  waiter_rec_t               waiter_d           [CONTEXT_COUNT];
  logic [OUT_BITS-1:0]       accepted_unsettled_d [CONTEXT_COUNT];
  logic [REGION_ID_BITS-1:0] ctx_region_id_d    [CONTEXT_COUNT];
  logic [INST_BITS-1:0]      ctx_inst_id_d      [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0]  ctx_holds_inst_d;
  logic [CONTEXT_COUNT-1:0]  end_declared_d;
  logic [CONTEXT_COUNT-1:0]  state_free_seen_d;
  logic [CONTEXT_COUNT-1:0]  rdone_req_pending_d;
  logic [CONTEXT_COUNT-1:0]  drain_active_d;
  logic [GEN_BITS-1:0]       drain_gen_d        [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0]  fault_sticky_d;
  logic [4:0]                fault_code_d       [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0]  reuse_blocked_d;

  logic [CTX_BITS-1:0]       waiter_fifo_d      [CONTEXT_COUNT];
  logic [WCNT_BITS-1:0]      waiter_cnt_d;

  inst_rec_t                 inst_tbl_d         [INSTANCES];
  logic [INST_BITS-1:0]      inst_rr_ptr_d;
  logic [CTX_BITS-1:0]       e1_tie_rr_d;
  logic [REGION_ID_BITS-1:0] next_region_id_d;

  logic [CONTEXT_COUNT-1:0]  wake_pulse_d;
  logic [INST_BITS-1:0]      wake_inst_d        [CONTEXT_COUNT];
  logic [REGION_ID_BITS-1:0] wake_region_id_d   [CONTEXT_COUNT];

  logic [COUNTER_BITS-1:0]   d_grant, d_park, d_wake, d_sfree, d_rdone;
  logic [COUNTER_BITS-1:0]   d_fail_term, d_fault, d_consume, d_rclr, d_gsettle;

  // Scratch signals used inside always_comb
  logic [INSTANCES-1:0]      inst_avail_now;
  logic [INSTANCES-1:0]      inst_released_this_cycle;
  logic [CONTEXT_COUNT-1:0]  ctx_e1_new_grant;
  logic [CONTEXT_COUNT-1:0]  ctx_proto_fault;
  logic [4:0]                ctx_proto_fault_code [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0]  ctx_woken_this_cycle;

  always_comb begin
    // Default hold current state
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      phase_d[c]              = phase_q[c];
      pending_d[c]            = pending_q[c];
      waiter_d[c]             = waiter_q[c];
      accepted_unsettled_d[c] = accepted_unsettled_q[c];
      ctx_region_id_d[c]      = ctx_region_id_q[c];
      ctx_inst_id_d[c]        = ctx_inst_id_q[c];
      ctx_holds_inst_d[c]     = ctx_holds_inst_q[c];
      end_declared_d[c]       = end_declared_q[c];
      state_free_seen_d[c]    = state_free_seen_q[c];
      rdone_req_pending_d[c]  = rdone_req_pending_q[c];
      drain_active_d[c]       = drain_active_q[c];
      drain_gen_d[c]          = drain_gen_q[c];
      fault_sticky_d[c]       = fault_sticky_q[c];
      fault_code_d[c]         = fault_code_q[c];
      reuse_blocked_d[c]      = reuse_blocked_q[c];

      waiter_fifo_d[c]        = waiter_fifo_q[c];
      wake_pulse_d[c]         = 1'b0;
      wake_inst_d[c]          = '0;
      wake_region_id_d[c]     = '0;

      e1_grant_o[c]           = 1'b0;
      e1_park_o[c]            = 1'b0;
      e1_allow_o[c]           = 1'b0;
      e1_grant_inst_o[c]      = ctx_inst_id_q[c];
      e1_grant_region_id_o[c] = ctx_region_id_q[c];

      ctx_e1_new_grant[c]     = 1'b0;
      ctx_proto_fault[c]      = 1'b0;
      ctx_proto_fault_code[c] = FLT_NONE;
      ctx_woken_this_cycle[c] = 1'b0;
    end
    waiter_cnt_d      = waiter_cnt_q;
    inst_rr_ptr_d     = inst_rr_ptr_q;
    e1_tie_rr_d       = e1_tie_rr_q;
    next_region_id_d  = next_region_id_q;

    for (int k = 0; k < INSTANCES; k++) begin
      inst_tbl_d[k]               = inst_tbl_q[k];
      inst_avail_now[k]           = !inst_tbl_q[k].busy;
      inst_released_this_cycle[k] = 1'b0;
    end

    d_grant     = '0;
    d_park      = '0;
    d_wake      = '0;
    d_sfree     = '0;
    d_rdone     = '0;
    d_fail_term = '0;
    d_fault     = '0;
    d_consume   = '0;
    d_rclr      = '0;
    d_gsettle   = '0;

    // -------------------------------------------------------------------------
    // STEP 1: Release phase (release-before-grant; freed instances become
    // allocatable on the NEXT cycle so same-cycle release+req never double-grants
    // or jumps ahead of older waiters — wake_coalesce).
    // -------------------------------------------------------------------------
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      // 1a. Reliable W6 region_done ack on success path
      if (w6_region_done_valid_o[c] && w6_region_done_ack_i[c]) begin
        rdone_req_pending_d[c] = 1'b0;
        state_free_seen_d[c]   = 1'b0;
        end_declared_d[c]      = 1'b0;
        phase_d[c]             = PHASE_REGION_DONE;
        if (ctx_holds_inst_q[c]) begin
          int unsigned ik;
          ik = int'(ctx_inst_id_q[c]);
          if (ik < INSTANCES) begin
            inst_tbl_d[ik].busy          = 1'b0;
            inst_released_this_cycle[ik] = 1'b1;
          end
          ctx_holds_inst_d[c] = 1'b0;
        end
        ctx_region_id_d[c] = '0;
        d_rdone            = d_rdone + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
      end

      // 1b. Reliable W6 fail-terminal ack on cancel/fault drain path
      if (w6_fail_term_valid_o[c] && w6_fail_term_ack_i[c]) begin
        drain_active_d[c] = 1'b0;
        phase_d[c]        = PHASE_FAILED;
        if (ctx_holds_inst_q[c]) begin
          int unsigned ik;
          ik = int'(ctx_inst_id_q[c]);
          if (ik < INSTANCES) begin
            inst_tbl_d[ik].busy          = 1'b0;
            inst_released_this_cycle[ik] = 1'b1;
          end
          ctx_holds_inst_d[c] = 1'b0;
        end
        ctx_region_id_d[c] = '0;
        d_fail_term        = d_fail_term + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
      end

      // 1c. Ordinary redirect settling an unaccepted grant (grant_then_redirect)
      if (ctx_redirect_i[c] && !ctx_cancel_i[c] && !ctx_fault_i[c] &&
          (phase_q[c] == PHASE_GRANTED)) begin
        phase_d[c] = PHASE_IDLE;
        if (pending_q[c].valid) begin
          pending_d[c].valid = 1'b0;
          d_rclr = d_rclr + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
        end
        if (ctx_holds_inst_q[c]) begin
          int unsigned ik;
          ik = int'(ctx_inst_id_q[c]);
          if (ik < INSTANCES) begin
            inst_tbl_d[ik].busy          = 1'b0;
            inst_released_this_cycle[ik] = 1'b1;
          end
          ctx_holds_inst_d[c] = 1'b0;
        end
        ctx_region_id_d[c] = '0;
        d_gsettle          = d_gsettle + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
      end
    end

    // -------------------------------------------------------------------------
    // STEP 2: Prune any parked waiter being redirected/cancelled/faulted NOW
    // before wake selection so a dying waiter is never granted a free instance.
    // -------------------------------------------------------------------------
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      if (waiter_q[c].valid && (ctx_redirect_i[c] || ctx_cancel_i[c] || ctx_fault_i[c])) begin
        // Remove c from waiter_fifo_d preserving order
        logic [CTX_BITS-1:0] new_fifo [CONTEXT_COUNT];
        logic [WCNT_BITS-1:0] new_cnt;
        new_cnt = '0;
        for (int i = 0; i < CONTEXT_COUNT; i++) begin
          new_fifo[i] = '0;
        end
        for (int i = 0; i < CONTEXT_COUNT; i++) begin
          if ((i < int'(waiter_cnt_d)) && (int'(waiter_fifo_d[i]) != c)) begin
            new_fifo[int'(new_cnt)] = waiter_fifo_d[i];
            new_cnt = new_cnt + {{(WCNT_BITS-1){1'b0}}, 1'b1};
          end
        end
        for (int i = 0; i < CONTEXT_COUNT; i++) begin
          waiter_fifo_d[i] = new_fifo[i];
        end
        waiter_cnt_d     = new_cnt;
        waiter_d[c].valid = 1'b0;

        if (ctx_cancel_i[c] || ctx_fault_i[c]) begin
          // Step 10 records fault_sticky_d / fault_code_d / d_fault uniformly
          phase_d[c]         = PHASE_FAILED;
          pending_d[c].valid = 1'b0;
          d_fail_term        = d_fail_term + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
        end else begin
          // Ordinary redirect of parked waiter: head becomes eligible again
          phase_d[c] = PHASE_IDLE;
          if (pending_q[c].valid) begin
            pending_d[c].valid = 1'b0;
            d_rclr = d_rclr + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
          end
        end
      end
    end

    // -------------------------------------------------------------------------
    // STEP 3: Event-driven old-FIFO wake on ALREADY-free instances
    // (Strict priority over any fresh E1 request arriving this cycle; fixed RR
    // over free instances when INSTANCES > 1, degenerates to 0 for N=1).
    // -------------------------------------------------------------------------
    for (int pass = 0; pass < INSTANCES; pass++) begin
      if (waiter_cnt_d > '0) begin
        // Pick free instance using fixed RR starting at inst_rr_ptr_d
        logic found_inst;
        int   sel_inst;
        found_inst = 1'b0;
        sel_inst   = 0;
        for (int off = 0; off < INSTANCES; off++) begin
          int cand;
          cand = (int'(inst_rr_ptr_d) + off) % INSTANCES;
          if (!found_inst && inst_avail_now[cand]) begin
            found_inst = 1'b1;
            sel_inst   = cand;
          end
        end

        if (found_inst) begin
          int wctx;
          wctx = int'(waiter_fifo_d[0]);
          if (wctx < CONTEXT_COUNT) begin
            // Pop oldest waiter from FIFO
            for (int i = 0; i < CONTEXT_COUNT - 1; i++) begin
              waiter_fifo_d[i] = waiter_fifo_d[i + 1];
            end
            waiter_fifo_d[CONTEXT_COUNT - 1] = '0;
            waiter_cnt_d = waiter_cnt_d - {{(WCNT_BITS-1){1'b0}}, 1'b1};

            waiter_d[wctx].valid       = 1'b0;
            inst_avail_now[sel_inst]   = 1'b0;
            inst_tbl_d[sel_inst].busy            = 1'b1;
            inst_tbl_d[sel_inst].owner           = CTX_BITS'(wctx);
            inst_tbl_d[sel_inst].owner_gen       = ctx_gen_i[wctx];
            inst_tbl_d[sel_inst].region_id       = next_region_id_d;
            inst_tbl_d[sel_inst].last_grant_tick = tick_q;

            phase_d[wctx]              = PHASE_GRANTED;
            ctx_holds_inst_d[wctx]     = 1'b1;
            ctx_inst_id_d[wctx]        = INST_BITS'(sel_inst);
            ctx_region_id_d[wctx]      = next_region_id_d;

            wake_pulse_d[wctx]         = 1'b1;
            wake_inst_d[wctx]          = INST_BITS'(sel_inst);
            wake_region_id_d[wctx]     = next_region_id_d;
            ctx_woken_this_cycle[wctx] = 1'b1;

            next_region_id_d           = next_region_id_d + {{(REGION_ID_BITS-1){1'b0}}, 1'b1};
            inst_rr_ptr_d              = INST_BITS'((sel_inst + 1) % INSTANCES);
            d_wake                     = d_wake + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
            d_grant                    = d_grant + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
          end
        end
      end
    end

    // -------------------------------------------------------------------------
    // STEP 4: E1 Pre-Queue Request / Park (W2 dispatch head, NOT yet in RVV queue)
    // E1 MAY read pending_q[c] read-only, NEVER consumes pending_q[c]!
    // -------------------------------------------------------------------------
    begin
      logic e1_tie_seen;
      int   e1_req_count;
      e1_req_count = 0;
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (e1_req_valid_i[c]) e1_req_count = e1_req_count + 1;
      end
      e1_tie_seen = (e1_req_count > 1);

      for (int off = 0; off < CONTEXT_COUNT; off++) begin
        int c;
        c = (int'(e1_tie_rr_q) + off) % CONTEXT_COUNT;
        if (e1_req_valid_i[c] && !ctx_cancel_i[c] && !ctx_fault_i[c] && !ctx_redirect_i[c] &&
            !ctx_woken_this_cycle[c]) begin
          if ((phase_q[c] == PHASE_FAILED) || (phase_q[c] == PHASE_CANCEL_DRAIN)) begin
            // Fail-stop: never resumes execution
            e1_allow_o[c] = 1'b0;
          end else if (!pending_q[c].valid) begin
            // No armed declaration: allowed only if already in ACTIVE region
            if (phase_q[c] == PHASE_ACTIVE) begin
              e1_allow_o[c] = 1'b1;
            end else if ((phase_q[c] == PHASE_END_DRAIN) || (phase_q[c] == PHASE_REGION_DONE)) begin
              ctx_proto_fault[c]      = 1'b1;
              ctx_proto_fault_code[c] = FLT_TOUCH_AFTER_END;
            end else begin
              ctx_proto_fault[c]      = 1'b1;
              ctx_proto_fault_code[c] = FLT_TOUCH_WITHOUT_BINDING;
            end
          end else begin
            // pending_q[c] is ARMED (read-only peek here; consumed ONLY at E2)
            if (pending_q[c].generation != ctx_gen_i[c]) begin
              ctx_proto_fault[c]      = 1'b1;
              ctx_proto_fault_code[c] = FLT_STALE_GENERATION;
            end else if (pending_q[c].kind == DECL_REGION_START) begin
              if (phase_q[c] == PHASE_GRANTED) begin
                // Idempotent: grant already stands while head stalled on RvvFrontEnd (U4)
                e1_grant_o[c]           = 1'b1;
                e1_allow_o[c]           = 1'b1;
                e1_grant_inst_o[c]      = ctx_inst_id_q[c];
                e1_grant_region_id_o[c] = ctx_region_id_q[c];
              end else if (phase_q[c] == PHASE_PARKED) begin
                // Idempotent: waiter already exists, never duplicate
                e1_park_o[c]  = 1'b1;
                e1_allow_o[c] = 1'b0;
              end else if ((phase_q[c] == PHASE_IDLE) || (phase_q[c] == PHASE_REGION_DONE)) begin
                // Fresh lease request: grant immediately if an instance is ALREADY
                // free (not released this beat) and no older waiters remain
                logic found_inst;
                int   sel_inst;
                found_inst = 1'b0;
                sel_inst   = 0;
                if (waiter_cnt_d == '0) begin
                  for (int ioff = 0; ioff < INSTANCES; ioff++) begin
                    int cand;
                    cand = (int'(inst_rr_ptr_d) + ioff) % INSTANCES;
                    if (!found_inst && inst_avail_now[cand]) begin
                      found_inst = 1'b1;
                      sel_inst   = cand;
                    end
                  end
                end

                if (found_inst) begin
                  inst_avail_now[sel_inst]             = 1'b0;
                  inst_tbl_d[sel_inst].busy            = 1'b1;
                  inst_tbl_d[sel_inst].owner           = CTX_BITS'(c);
                  inst_tbl_d[sel_inst].owner_gen       = ctx_gen_i[c];
                  inst_tbl_d[sel_inst].region_id       = next_region_id_d;
                  inst_tbl_d[sel_inst].last_grant_tick = tick_q;

                  phase_d[c]              = PHASE_GRANTED;
                  ctx_holds_inst_d[c]     = 1'b1;
                  ctx_inst_id_d[c]        = INST_BITS'(sel_inst);
                  ctx_region_id_d[c]      = next_region_id_d;

                  e1_grant_o[c]           = 1'b1;
                  e1_allow_o[c]           = 1'b1;
                  e1_grant_inst_o[c]      = INST_BITS'(sel_inst);
                  e1_grant_region_id_o[c] = next_region_id_d;
                  ctx_e1_new_grant[c]     = 1'b1;

                  next_region_id_d        = next_region_id_d + {{(REGION_ID_BITS-1){1'b0}}, 1'b1};
                  inst_rr_ptr_d           = INST_BITS'((sel_inst + 1) % INSTANCES);
                  d_grant                 = d_grant + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
                end else begin
                  // No free instance -> register sole waiter at E1 (requires_accepted=false)
                  e1_park_o[c]                  = 1'b1;
                  e1_allow_o[c]                 = 1'b0;
                  phase_d[c]                    = PHASE_PARKED;
                  waiter_d[c].valid             = 1'b1;
                  waiter_d[c].ctx_id            = CTX_BITS'(c);
                  waiter_d[c].region_id         = '0;
                  waiter_d[c].requested_at_tick = tick_q;
                  waiter_d[c].head_inst_seq     = e1_head_op_seq_i[c];
                  waiter_d[c].mode_snapshot     = e1_mode_snapshot_i[c];
                  waiter_d[c].generation        = ctx_gen_i[c];
                  if (int'(waiter_cnt_d) < CONTEXT_COUNT) begin
                    waiter_fifo_d[int'(waiter_cnt_d)] = CTX_BITS'(c);
                    waiter_cnt_d = waiter_cnt_d + {{(WCNT_BITS-1){1'b0}}, 1'b1};
                  end
                  d_park = d_park + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
                end
              end else begin
                ctx_proto_fault[c]      = 1'b1;
                ctx_proto_fault_code[c] = FLT_NESTED_START;
              end
            end else if ((pending_q[c].kind == DECL_CHAIN_FIRST) ||
                         (pending_q[c].kind == DECL_CHAIN_CONTINUE) ||
                         (pending_q[c].kind == DECL_CHAIN_FINAL)) begin
              if (phase_q[c] == PHASE_ACTIVE) begin
                e1_allow_o[c] = 1'b1;
              end else if ((phase_q[c] == PHASE_END_DRAIN) || (phase_q[c] == PHASE_REGION_DONE)) begin
                ctx_proto_fault[c]      = 1'b1;
                ctx_proto_fault_code[c] = FLT_TOUCH_AFTER_END;
              end else begin
                ctx_proto_fault[c]      = 1'b1;
                ctx_proto_fault_code[c] = FLT_TOUCH_WITHOUT_BINDING;
              end
            end else begin
              // REGION_END pending cannot be consumed by a tile target at E1
              ctx_proto_fault[c]      = 1'b1;
              ctx_proto_fault_code[c] = FLT_TOUCH_AFTER_END;
            end
          end
        end
      end

      if (e1_tie_seen) begin
        e1_tie_rr_d = CTX_BITS'((int'(e1_tie_rr_q) + 1) % CONTEXT_COUNT);
      end
    end

    // -------------------------------------------------------------------------
    // STEP 5: E2 Consume (RvvFrontEnd accepted beat) & Backend Op Settle
    // -------------------------------------------------------------------------
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      logic [OUT_BITS-1:0] e2_inc;
      logic [OUT_BITS-1:0] settle_dec;
      e2_inc     = '0;
      settle_dec = '0;

      if (e2_accept_valid_i[c]) begin
        e2_inc = (e2_accept_count_i[c] == 3'd0)
                 ? {{(OUT_BITS-1){1'b0}}, 1'b1}
                 : {{(OUT_BITS-3){1'b0}}, e2_accept_count_i[c]};

        if (phase_q[c] == PHASE_PARKED) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_ACCEPTED_WHILE_PARKED;
          e2_inc                  = '0;
        end else if ((phase_q[c] == PHASE_CANCEL_DRAIN) || (phase_q[c] == PHASE_FAILED)) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_TOUCH_WITHOUT_BINDING;
          e2_inc                  = '0;
        end else if (pending_q[c].valid) begin
          if (pending_q[c].generation != ctx_gen_i[c]) begin
            ctx_proto_fault[c]      = 1'b1;
            ctx_proto_fault_code[c] = FLT_STALE_GENERATION;
            e2_inc                  = '0;
          end else if (pending_q[c].kind == DECL_REGION_START) begin
            if ((phase_q[c] == PHASE_GRANTED) || ctx_e1_new_grant[c]) begin
              pending_d[c].valid = 1'b0; // UNIQUE atomic consume!
              phase_d[c]         = PHASE_ACTIVE;
              d_consume          = d_consume + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
            end else begin
              ctx_proto_fault[c]      = 1'b1;
              ctx_proto_fault_code[c] = FLT_ACCEPTED_WITHOUT_GRANT;
              e2_inc                  = '0;
            end
          end else if ((pending_q[c].kind == DECL_CHAIN_FIRST) ||
                       (pending_q[c].kind == DECL_CHAIN_CONTINUE) ||
                       (pending_q[c].kind == DECL_CHAIN_FINAL)) begin
            if (phase_q[c] == PHASE_ACTIVE) begin
              pending_d[c].valid = 1'b0; // UNIQUE atomic consume!
              d_consume          = d_consume + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
            end else begin
              ctx_proto_fault[c]      = 1'b1;
              ctx_proto_fault_code[c] = FLT_TOUCH_WITHOUT_BINDING;
              e2_inc                  = '0;
            end
          end else begin
            ctx_proto_fault[c]      = 1'b1;
            ctx_proto_fault_code[c] = FLT_TOUCH_AFTER_END;
            e2_inc                  = '0;
          end
        end else begin
          // No pending declaration: legal ONLY for subsequent tile ops in ACTIVE
          if (phase_q[c] == PHASE_ACTIVE) begin
            // Accepted op tracked in accepted_unsettled_d
          end else if ((phase_q[c] == PHASE_END_DRAIN) || (phase_q[c] == PHASE_REGION_DONE)) begin
            ctx_proto_fault[c]      = 1'b1;
            ctx_proto_fault_code[c] = FLT_TOUCH_AFTER_END;
            e2_inc                  = '0;
          end else begin
            ctx_proto_fault[c]      = 1'b1;
            ctx_proto_fault_code[c] = FLT_CONSUME_WITHOUT_PENDING;
            e2_inc                  = '0;
          end
        end
      end

      // Backend settlement (real completion or cancel isolation)
      if (op_settle_valid_i[c]) begin
        settle_dec = (op_settle_count_i[c] == 3'd0)
                     ? {{(OUT_BITS-1){1'b0}}, 1'b1}
                     : {{(OUT_BITS-3){1'b0}}, op_settle_count_i[c]};
        if ({1'b0, accepted_unsettled_q[c]} + {1'b0, e2_inc} < {1'b0, settle_dec}) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_SETTLE_WITHOUT_ACCEPT;
          settle_dec              = '0;
        end
      end

      accepted_unsettled_d[c] = accepted_unsettled_q[c] + e2_inc - settle_dec;

      // -----------------------------------------------------------------------
      // STEP 6: Explicit REGION_END accept, state_free, region_done_req
      // -----------------------------------------------------------------------
      if (end_accept_i[c] && !ctx_cancel_i[c] && !ctx_fault_i[c]) begin
        if (phase_d[c] != PHASE_ACTIVE) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_TOUCH_WITHOUT_BINDING;
        end else if (pending_d[c].valid && (pending_d[c].kind != DECL_REGION_END)) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_ARMED_CONFLICT;
        end else begin
          if (pending_d[c].valid && (pending_d[c].kind == DECL_REGION_END)) begin
            pending_d[c].valid = 1'b0;
            d_consume          = d_consume + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
          end
          end_declared_d[c]    = 1'b1;
          state_free_seen_d[c] = 1'b0;
          phase_d[c]           = PHASE_END_DRAIN;
        end
      end

      // state_free: recycles state ONLY, does NOT release instance or wake waiter
      if (state_free_i[c] && !ctx_cancel_i[c] && !ctx_fault_i[c]) begin
        if (phase_d[c] != PHASE_END_DRAIN) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_STATE_FREE_BEFORE_END;
        end else if (accepted_unsettled_d[c] != '0) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_STATE_FREE_WITH_OUTSTANDING;
        end else if (!state_free_seen_q[c]) begin
          state_free_seen_d[c] = 1'b1;
          d_sfree              = d_sfree + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
        end
      end

      // region_done_req: requires END_DRAIN + settled + state_free first
      if (region_done_req_i[c] && !ctx_cancel_i[c] && !ctx_fault_i[c]) begin
        if (phase_d[c] != PHASE_END_DRAIN) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_REGION_DONE_BEFORE_END;
        end else if (accepted_unsettled_d[c] != '0) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_REGION_DONE_WITH_OUTSTANDING;
        end else if (!state_free_seen_d[c]) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_REGION_DONE_BEFORE_SFREE;
        end else begin
          rdone_req_pending_d[c] = 1'b1;
        end
      end

      // -----------------------------------------------------------------------
      // STEP 7: Software declaration CSR write (csrw cn_vdecl) — U1 no early bind
      // -----------------------------------------------------------------------
      if (decl_wr_valid_i[c] && !ctx_cancel_i[c] && !ctx_fault_i[c] && !ctx_redirect_i[c]) begin
        if ((decl_wr_kind_i[c] < DECL_REGION_START) || (decl_wr_kind_i[c] > DECL_CHAIN_FINAL)) begin
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_UNKNOWN_KIND;
        end else if (pending_d[c].valid) begin
          // A1: ARMED conflict
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_ARMED_CONFLICT;
        end else if ((decl_wr_kind_i[c] == DECL_REGION_START) &&
                     ((phase_d[c] == PHASE_PARKED) || (phase_d[c] == PHASE_GRANTED) ||
                      (phase_d[c] == PHASE_ACTIVE) || (phase_d[c] == PHASE_END_DRAIN) ||
                      (phase_d[c] == PHASE_CANCEL_DRAIN))) begin
          // F2: nested REGION_START
          ctx_proto_fault[c]      = 1'b1;
          ctx_proto_fault_code[c] = FLT_NESTED_START;
        end else if ((phase_d[c] != PHASE_FAILED) && (phase_d[c] != PHASE_CANCEL_DRAIN)) begin
          pending_d[c].valid      = 1'b1;
          pending_d[c].kind       = decl_wr_kind_i[c];
          pending_d[c].chain_id   = decl_wr_chain_id_i[c];
          pending_d[c].generation = ctx_gen_i[c];
        end
      end

      // -----------------------------------------------------------------------
      // STEP 8: Ordinary redirect (when NOT already handled in Step 1c/Step 2)
      // Clears pending so no later instruction silently inherits it (U3/U5).
      // -----------------------------------------------------------------------
      if (ctx_redirect_i[c] && !ctx_cancel_i[c] && !ctx_fault_i[c] &&
          (phase_q[c] != PHASE_GRANTED) && (phase_q[c] != PHASE_PARKED)) begin
        if (pending_d[c].valid) begin
          pending_d[c].valid = 1'b0;
          d_rclr             = d_rclr + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
        end
      end

      // -----------------------------------------------------------------------
      // STEP 9: Safe generation advance / slot-reuse guard (cannot bypass drain!)
      // -----------------------------------------------------------------------
      if (ctx_advance_gen_i[c]) begin
        if (obligations_closed_o[c] && !ctx_holds_inst_d[c] &&
            (accepted_unsettled_d[c] == '0) && !waiter_d[c].valid && !drain_active_d[c]) begin
          pending_d[c].valid     = 1'b0;
          phase_d[c]             = PHASE_IDLE;
          ctx_region_id_d[c]     = '0;
          end_declared_d[c]      = 1'b0;
          state_free_seen_d[c]   = 1'b0;
          rdone_req_pending_d[c] = 1'b0;
          fault_sticky_d[c]      = 1'b0;
          fault_code_d[c]        = FLT_NONE;
          reuse_blocked_d[c]     = 1'b0;
        end else begin
          // Refuse premature slot reuse: obligations or instance still open!
          reuse_blocked_d[c] = 1'b1;
          if ((phase_d[c] == PHASE_ACTIVE) || (phase_d[c] == PHASE_GRANTED)) begin
            ctx_proto_fault[c]      = 1'b1;
            ctx_proto_fault_code[c] = FLT_EXIT_WITHOUT_END;
          end else if (phase_d[c] == PHASE_END_DRAIN) begin
            ctx_proto_fault[c]      = 1'b1;
            ctx_proto_fault_code[c] = FLT_EXIT_BEFORE_REGION_DONE;
          end
        end
      end

      // -----------------------------------------------------------------------
      // STEP 10: Task cancel / fault / protocol-fault fail-stop transition
      // Never resumes execution; NEVER publishes success region_done;
      // retains drain record & holds instance until accepted_unsettled==0 AND
      // W6 reliably acks the failure terminal!
      // -----------------------------------------------------------------------
      if (ctx_cancel_i[c] || ctx_fault_i[c] || ctx_proto_fault[c]) begin
        logic [4:0] fcode;
        fcode = ctx_proto_fault[c] ? ctx_proto_fault_code[c] : FLT_CANCEL_OR_EXT_FAULT;

        if (!fault_sticky_d[c]) begin
          fault_sticky_d[c] = 1'b1;
          fault_code_d[c]   = fcode;
          if (ctx_proto_fault[c] || ctx_fault_i[c]) begin
            d_fault = d_fault + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
          end
        end

        pending_d[c].valid     = 1'b0;
        rdone_req_pending_d[c] = 1'b0;

        // If a waiter somehow remains, remove it from FIFO
        if (waiter_d[c].valid) begin
          logic [CTX_BITS-1:0] new_fifo [CONTEXT_COUNT];
          logic [WCNT_BITS-1:0] new_cnt;
          new_cnt = '0;
          for (int i = 0; i < CONTEXT_COUNT; i++) new_fifo[i] = '0;
          for (int i = 0; i < CONTEXT_COUNT; i++) begin
            if ((i < int'(waiter_cnt_d)) && (int'(waiter_fifo_d[i]) != c)) begin
              new_fifo[int'(new_cnt)] = waiter_fifo_d[i];
              new_cnt = new_cnt + {{(WCNT_BITS-1){1'b0}}, 1'b1};
            end
          end
          for (int i = 0; i < CONTEXT_COUNT; i++) waiter_fifo_d[i] = new_fifo[i];
          waiter_cnt_d      = new_cnt;
          waiter_d[c].valid = 1'b0;
        end

        if (ctx_holds_inst_d[c] || (accepted_unsettled_d[c] != '0)) begin
          // Must drain obligations AND publish unique W6 failure terminal before
          // releasing the instance!
          phase_d[c] = PHASE_CANCEL_DRAIN;
          if (!drain_active_q[c]) begin
            drain_active_d[c] = 1'b1;
            drain_gen_d[c]    = ctx_gen_i[c];
          end
        end else if (phase_d[c] != PHASE_FAILED) begin
          // No instance held (e.g., IDLE/PARKED/REGION_DONE): enter FAILED directly
          phase_d[c] = PHASE_FAILED;
          if (phase_q[c] != PHASE_PARKED) begin
            // (PHASE_PARKED cancel already counted fail_term in Step 2)
            d_fail_term = d_fail_term + {{(COUNTER_BITS-1){1'b0}}, 1'b1};
          end
        end
      end
    end
  end

  // ---------------------------------------------------------------------------
  // Sequential state update
  // ---------------------------------------------------------------------------
  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      tick_q           <= '0;
      next_region_id_q <= {{(REGION_ID_BITS-1){1'b0}}, 1'b1}; // region_id starts at 1 (0 = none)
      waiter_cnt_q     <= '0;
      inst_rr_ptr_q    <= '0;
      e1_tie_rr_q      <= '0;

      ctx_holds_inst_q    <= '0;
      end_declared_q      <= '0;
      state_free_seen_q   <= '0;
      rdone_req_pending_q <= '0;
      drain_active_q      <= '0;
      fault_sticky_q      <= '0;
      reuse_blocked_q     <= '0;
      wake_pulse_q        <= '0;

      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        phase_q[c]              <= PHASE_IDLE;
        pending_q[c]            <= '0;
        waiter_q[c]             <= '0;
        accepted_unsettled_q[c] <= '0;
        ctx_region_id_q[c]      <= '0;
        ctx_inst_id_q[c]        <= '0;
        drain_gen_q[c]          <= '0;
        fault_code_q[c]         <= FLT_NONE;
        waiter_fifo_q[c]        <= '0;
        wake_inst_q[c]          <= '0;
        wake_region_id_q[c]     <= '0;
      end
      for (int k = 0; k < INSTANCES; k++) begin
        inst_tbl_q[k] <= '0;
      end

      pmu_grant_cnt_q          <= '0;
      pmu_park_cnt_q           <= '0;
      pmu_wake_cnt_q           <= '0;
      pmu_state_free_cnt_q     <= '0;
      pmu_region_done_cnt_q    <= '0;
      pmu_fail_term_cnt_q      <= '0;
      pmu_fault_cnt_q          <= '0;
      pmu_consume_cnt_q        <= '0;
      pmu_redirect_clear_cnt_q <= '0;
      pmu_grant_settled_cnt_q  <= '0;
    end else begin
      tick_q           <= tick_q + {{(TICK_BITS-1){1'b0}}, 1'b1};
      next_region_id_q <= next_region_id_d;
      waiter_cnt_q     <= waiter_cnt_d;
      inst_rr_ptr_q    <= inst_rr_ptr_d;
      e1_tie_rr_q      <= e1_tie_rr_d;

      ctx_holds_inst_q    <= ctx_holds_inst_d;
      end_declared_q      <= end_declared_d;
      state_free_seen_q   <= state_free_seen_d;
      rdone_req_pending_q <= rdone_req_pending_d;
      drain_active_q      <= drain_active_d;
      fault_sticky_q      <= fault_sticky_d;
      reuse_blocked_q     <= reuse_blocked_d;
      wake_pulse_q        <= wake_pulse_d;

      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        phase_q[c]              <= phase_d[c];
        pending_q[c]            <= pending_d[c];
        waiter_q[c]             <= waiter_d[c];
        accepted_unsettled_q[c] <= accepted_unsettled_d[c];
        ctx_region_id_q[c]      <= ctx_region_id_d[c];
        ctx_inst_id_q[c]        <= ctx_inst_id_d[c];
        drain_gen_q[c]          <= drain_gen_d[c];
        fault_code_q[c]         <= fault_code_d[c];
        waiter_fifo_q[c]        <= waiter_fifo_d[c];
        wake_inst_q[c]          <= wake_inst_d[c];
        wake_region_id_q[c]     <= wake_region_id_d[c];
      end
      for (int k = 0; k < INSTANCES; k++) begin
        inst_tbl_q[k] <= inst_tbl_d[k];
      end

      pmu_grant_cnt_q          <= sat_add(pmu_grant_cnt_q, d_grant);
      pmu_park_cnt_q           <= sat_add(pmu_park_cnt_q, d_park);
      pmu_wake_cnt_q           <= sat_add(pmu_wake_cnt_q, d_wake);
      pmu_state_free_cnt_q     <= sat_add(pmu_state_free_cnt_q, d_sfree);
      pmu_region_done_cnt_q    <= sat_add(pmu_region_done_cnt_q, d_rdone);
      pmu_fail_term_cnt_q      <= sat_add(pmu_fail_term_cnt_q, d_fail_term);
      pmu_fault_cnt_q          <= sat_add(pmu_fault_cnt_q, d_fault);
      pmu_consume_cnt_q        <= sat_add(pmu_consume_cnt_q, d_consume);
      pmu_redirect_clear_cnt_q <= sat_add(pmu_redirect_clear_cnt_q, d_rclr);
      pmu_grant_settled_cnt_q  <= sat_add(pmu_grant_settled_cnt_q, d_gsettle);
    end
  end

endmodule
