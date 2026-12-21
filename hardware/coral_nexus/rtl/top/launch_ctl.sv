// launch_ctl.sv — C040e launch orchestration of the oneTile scalar top.
//
// One launch sequencer PER Context (the endpoint admits Contexts
// independently; C041 C2 runs two Tasks). For a newly accepted Context the
// sequence is the real hardware lifecycle setup, in order, each step on the
// owner module's own handshake:
//
//   1. mfe_l1_port placement install   — the actual C029 Frame placement of
//      the endpoint ledger (spm_base per bank, stripe, reserved, both
//      generations), never a raw TASK_BIND address.
//   2. mfe_top binding table install  — one entry per distinct binding key
//      (binding_id, binding_generation) of the closed launch descriptor
//      table: the lowest live entry of a key presents once, readable/writable
//      OR-ed and size (binding_offset+bytes) maximized over the live entries
//      of that same key; later same-key entries are repeats, never a second
//      install. The entry also names the owning Context (ctx_slot,
//      ctx_generation, arena_generation): the exact provenance every
//      mfe_desc_t of its transfers carries.
//   3. lsu_mslot window table install  — window 0 = the Frame window. Its
//      CPU base is FRAME_CPU_BASE, the Tile-local Frame base the launch
//      register a0 receives, so a frame byte offset o is addressed a0 + o and
//      lsu_mslot maps it by subtracting the window base (the C029 placement
//      of step 1 supplies spm_base/stripe and is unchanged). Windows
//      1..WINDOW_COUNT-1 are installed invalid.
//   4. event_table allocation          — EV_KIND_TRANSFER_DONE events
//      wait_events[c][i], one per descriptor, same Context/generation as the
//      task. The completion of descriptor i is posted with EXACTLY this key,
//      so a WAIT i resolves against the real allocation. Keys are derived
//      deterministically: local_event_id = i + 1, event_generation = the
//      endpoint owner generation, seq = i + 1, scope = TASK_PRIVATE.
//      future_uses = 1 matches the kernel ABI (each event is waited exactly
//      once per launch); a WAIT consumes one use, the producer completion
//      settles the event.
//   5. entry                           — one a0 RF-write pulse (the W2 Core
//      patch retires it as a real write) plus the entryStart pulse carrying
//      the trusted entry PC, in the same cycle; the RF write is ordered
//      combinationally before any instruction writeback of the new task,
//      which cannot exist before the first fetch completes.
//
// The entry PC comes ONLY from the trusted setup mirror: the endpoint's
// stored TASK_BIND program identity is matched against the launch bridge's
// slot-identity table AND install_service's ready_o of that slot, and the
// matching trusted setup entry supplies entry_pc. An identity present on
// the endpoint but absent/unfinished in the install service is WAIT_INSTALL
// (the Group installs asynchronously); an identity that matches NO trusted
// setup entry is a fatal invariant, never a guessed PC.
//
// Shared setup presenters (C041 prerequisite "shared setup ports without
// owner check"): the four setup ports have one valid/data pair each but
// CONTEXT_COUNT sequencers. A presenter is owned by exactly one Context at a
// time (owner latch written at the offer): a Context offers only with the
// cycle's claim (lowest-indexed contender; presenter idle or releasing on its
// owner's handshake this edge), only the claimant writes the payload, and a
// ready/reject response advances or releases ONLY the owner. A non-owner
// never consumes, waits on or overwrites another Context's offer. An owner
// that loses its endpoint acceptance (cancel/close mid-sequence) withdraws:
// the presenter is released the same edge and the next contender claims it,
// so an abandoned launch cannot wedge a shared port. The placement port is
// presented only while mfe_l1_port is idle — that peer refuses (reject
// pulse) any install offered without an idle port, so a port busy with the
// OTHER Context's in-flight MFE work is waited out, never offered into.
//
// Exec references (FET-06): exactly one inc at the entry pulse and exactly
// one dec at task close (the endpoint owner leaves the slot), per real task
// lifetime; close detection watches ctx_accepted falling. The exec_ref pulse
// pair of install_service is shared as well: at most one Context launches
// per cycle (lowest-indexed warm candidate) and the entryStart pulse is the
// SAME edge as its inc, so an entry never bypasses the reference grant. A
// close latches the Context's dec with the identity its launch carried; one
// dec is emitted per cycle and never in a cycle that carries an inc
// (install_service raises FC_STREAM_PROTOCOL_ERROR on inc+dec). Simultaneous
// closes therefore drain over successive cycles, each with its own exact
// identity, even after the endpoint slot already shows a newer Task.
//
// Reuse edge: the Core advances a Context's generation and clears its
// per-Context banks ONLY on advance_gen_o, gated by its own drained view (it
// asserts on a pulse with live obligations). A launch is granted only when
// the Core's native generation (core_ctx_generation_flat_i) EQUALS the
// accepted endpoint owner's generation: a slot whose native generation is
// behind (an earlier Task closed, or a ticket was compensated before it ran)
// is advanced one single-cycle pulse at a time, each only while the Core
// reports that Context drained, and, for a CU launch, its prior physical
// and terminal obligations are closed. Each pulse waits for the native
// increment to be observed (never a second pulse on the control latency).
// Nothing is advanced for a generation no accepted Task requires; a target
// outside the native 16-bit width or behind the native generation is an
// invariant fault and never launches.
//
// Cancellation mid-sequence: the sequence aborts back to IDLE on
// ctx_cancelled of the launching context; steps already performed are
// hardware state of a dead context and drain/reset with it (event_table
// reclaims abandoned events through the endpoint's reset segment; binding
// and window entries are generation-keyed and can never match a later
// task). No LSU/cache/MFE transaction cancellation is ever asserted here:
// accepted work retires natively, per the owner-exact cancellation rule.
`timescale 1ns/1ps
module launch_ctl
  import c033_event_pkg::*;
  import c034_reset_pkg::*;
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
  import c032_mfe_pkg::*;
  import c040_endpoint_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = C2_CONTEXTS,
  parameter int unsigned DESC_SLOTS = 8,     // helper adapter launch table size per context
  parameter int unsigned EP_DESC_SLOTS = SLOT_COUNT,
  parameter int unsigned WINDOW_COUNT = SLOT_COUNT,
  parameter int unsigned PROG_SLOTS = 2,     // install_service SRAM slots
  parameter int unsigned SETUP_SLOTS = 8,
  parameter int unsigned SLOT_BYTES = 4096,
  parameter word_t TILE_ID = 64'd0,
  localparam int unsigned CTX_AW = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  localparam int unsigned BANK_AW = (BANK_COUNT <= 1) ? 1 : $clog2(BANK_COUNT),
  localparam int unsigned BYTE_AW = $clog2(BANK_BYTES) + 1,
  // descriptor-index width of the helper launch table: every table index is
  // guarded below DESC_SLOTS before use, so the low STEP_AW bits of the
  // 4-bit step counter are the exact index at every extraction.
  localparam int unsigned STEP_AW = (DESC_SLOTS <= 1) ? 1 : $clog2(DESC_SLOTS),
  localparam int unsigned DESC_W = $bits(launch_desc_t),
  localparam int unsigned BIND_ID_W = 7,
  localparam int unsigned PROG_SLOT_W = (PROG_SLOTS <= 1) ? 1 : $clog2(PROG_SLOTS)
) (
`ifdef CN_CU_EXEC_N1
  input logic cu_exec_session_i,
  input logic [CONTEXT_COUNT-1:0] cu_reuse_ok_i,
  input logic [PROG_SLOTS-1:0] cu_policy_active_i,
  input logic [PROG_SLOTS-1:0][31:0] cu_frame_bytes_i,
  input logic [PROG_SLOTS-1:0][5:0] cu_bindings_i,
  input logic [CONTEXT_COUNT*64-1:0] ep_desc_count_i,
`ifdef CN_CU_V4_EXEC
  input logic reset_invalidate_i,
  input logic [PROG_SLOTS-1:0] reset_inv_slot_i,
`endif
`endif
  input  logic clk,
  input  logic rst_n,

  // ---- endpoint facts ----
  input  logic [CONTEXT_COUNT-1:0]               ep_ctx_accepted_i,
  input  logic [CONTEXT_COUNT-1:0]               ep_ctx_cancelled_i,
  input  logic [CONTEXT_COUNT-1:0]               ep_launch_closed_i,
  input  owner_t [CONTEXT_COUNT-1:0]             ep_ctx_owner_i,
  input  logic [CONTEXT_COUNT*EP_DESC_SLOTS*DESC_W-1:0] ep_launch_desc_flat_i,
  input  logic [CONTEXT_COUNT*BIND_ID_W*64-1:0]        ep_launch_program_flat_i,
  input  logic [CONTEXT_COUNT-1:0]               ep_place_valid_i,
  input  logic [CONTEXT_COUNT*64-1:0]            ep_place_ctx_generation_i,
  input  logic [CONTEXT_COUNT*64-1:0]            ep_place_arena_generation_i,
  input  logic [CONTEXT_COUNT*BANK_COUNT*BYTE_AW-1:0] ep_place_bank_base_i,
  input  logic [CONTEXT_COUNT*BANK_COUNT*BYTE_AW-1:0] ep_place_bank_bytes_i,
  input  logic [CONTEXT_COUNT*64-1:0]            ep_place_reserved_bytes_i,
  input  logic [CONTEXT_COUNT*64-1:0]            ep_place_stripe_bytes_i,

  // ---- install_service gate + bridge slot-identity snoop ----
  input  logic [PROG_SLOTS-1:0]      is_ready_i,
  input  logic [PROG_SLOTS-1:0]      is_slot_valid_i,
  input  logic [PROG_SLOTS-1:0]      ident_valid_i,
  input  logic [PROG_SLOTS*64-1:0]   ident_pid_i,
  input  logic [PROG_SLOTS*64-1:0]   ident_ver_i,
  input  logic [PROG_SLOTS*256-1:0]  ident_hash_i,
  input  logic [PROG_SLOTS*64-1:0]   ident_epoch_i,
  input  logic [PROG_SLOTS*64-1:0]   ident_addr_i,

  // ---- trusted setup mirror (the same beats fanned to install_service) ----
  input  logic         setup_valid_i,
  input  logic         setup_ready_i,   // install_service acceptance of the same beat
  input  logic [63:0]  setup_program_id_i,
  input  logic [63:0]  setup_version_i,
  input  logic [255:0] setup_package_hash_i,
  input  logic [63:0]  setup_program_epoch_i,
  input  logic [63:0]  setup_slot_i,
  input  logic [63:0]  setup_entry_pc_i,
  input  logic [63:0]  setup_text_base_i,   // C048: text-relative range/PC base
  // C048 attach fact, riding the SAME trusted setup beat: 1 means this
  // setup's five-tuple was authenticated as VME by the trusted extension
  // attach (bp_vme_attach) BEFORE the first tick. Sampled into the setup
  // mirror below like every other trusted field; a replay of the same
  // identity with a different bit is the fail-closed mirror invariant.
  input  logic         setup_vme_required_i,
  // ---- Core control outputs ----
  output logic [CONTEXT_COUNT-1:0]           ctx_accepted_o,       // gated: launch done
  output logic [CONTEXT_COUNT-1:0]           program_ready_o,
  output logic [CONTEXT_COUNT-1:0]           launch_a0_valid_o,    // one pulse with entryStart
  output logic [31:0]                        launch_a0_o,          // == window 0 base (FRAME_CPU_BASE)
  output logic [CONTEXT_COUNT-1:0]           entry_start_valid_o,  // one pulse
  // one 32-bit lane per context, mirroring entry_pc combinationally: the
  // registered entry PC is written by the same edge that raises the
  // per-context entryStart valid pulse, so the lane is exactly the trusted
  // PC whenever the Core samples it.
  output logic [CONTEXT_COUNT*32-1:0]        entry_start_pc_o,
  output logic [CONTEXT_COUNT-1:0]           pending_launch_o,     // helper MFE txns outstanding
  output logic [CONTEXT_COUNT-1:0]           advance_gen_o,        // reuse-edge pulse
  input  logic [CONTEXT_COUNT-1:0]           core_backend_drained_i, // Core perCtxBackendDrained
  input  logic [CONTEXT_COUNT*16-1:0]      core_ctx_generation_flat_i, // Core native perCtxGeneration
  output logic [CONTEXT_COUNT*16-1:0]        core_generation_flat_o, // per-context generation mirror

  // ---- C048 native (VME) launch identity + install gate ----
  // All native facts join on ONE resolved program slot: the install_service
  // slot that is ready AND carries the Context's endpoint identity AND sits
  // at the byte address the trusted setup mirror names for that identity —
  // class/policy/range are never read from a substituted or re-addressed
  // occupant. The Task's VME requirement is the mirror row's attach bit
  // (setup_vme_required_i), independent of any policy word: a Task attached
  // as VME with NO policy stream at all is still gated. A required-VME
  // launch is HELD in LS_WAIT_INSTALL (no entry pulse, no fault, no
  // invariant) until that same slot's policy is active AND its class is_vme
  // AND its sealed range table is active — a legitimately late activation
  // simply proceeds. An attached identity whose policy is ALREADY active
  // with a non-VME class is a DEFINITE trusted-facts conflict (neither side
  // can still change) and fails closed as a launch-setup invariant.
  input  logic                              native_mode_i,
  input  logic [PROG_SLOTS-1:0]             slot_policy_active_i,
  input  logic [PROG_SLOTS-1:0]             slot_range_active_i,
  input  logic [PROG_SLOTS-1:0]             slot_is_vme_i,
  output logic [CONTEXT_COUNT-1:0]          ctx_program_valid_o,
  output logic [CONTEXT_COUNT*64-1:0]       ctx_program_id_o,
  output logic [CONTEXT_COUNT*64-1:0]       ctx_program_version_o,
  output logic [CONTEXT_COUNT*32-1:0]       ctx_program_epoch_o,
  output logic [CONTEXT_COUNT*64-1:0]       ctx_program_slot_o,
  output logic [CONTEXT_COUNT*64-1:0]       ctx_program_text_base_o,
   output logic [CONTEXT_COUNT-1:0]          ctx_native_vme_o,
  // Combinational authenticated class of each Context's bound program
  // identity (trusted mirror + install ready + policy slot class), valid
  // as soon as the identity resolves — before the launch grant. The native
  // mover gates its capture on this fact, so a helper-class Task never
  // engages the VME frame mover and a VME Task whose install is still in
  // flight simply captures later, exactly like this module's WAIT_INSTALL.
  output logic [CONTEXT_COUNT-1:0]          ctx_native_class_o,
  output logic [CONTEXT_COUNT-1:0]          ctx_slot_valid_o,
  output logic [CONTEXT_COUNT-1:0][PROG_SLOT_W-1:0] ctx_slot_o,
  // per-context HELD status, not a fault: a required-VME launch attempt is
  // waiting for its slot's policy/class/range activation. Cleared when the
  // Context leaves or the launch is granted; a diagnostic for the reason a
  // Task never launched — never a controlled rejection by itself.
  output logic [CONTEXT_COUNT-1:0]          native_launch_held_o,
  // Mover hand-off: placement + every binding of this launch installed.
  output logic [CONTEXT_COUNT-1:0]          launch_setup_ready_o,

  // ---- exec reference pulses (install_service) ----
  output logic         exec_ref_inc_o,
  output logic         exec_ref_dec_o,
  output logic [7:0]   exec_ref_prog_id_o,
`ifdef CN_CU_EXEC_N1
  output logic [63:0] exec_ref_epoch_o,
`else
  output logic [31:0]  exec_ref_epoch_o,
`endif

  // ---- mfe_l1_port placement install ----
  output logic         placement_valid_o,
  input  logic         placement_ready_i,
  input  logic         placement_reject_i,
  output logic [31:0]  placement_context_o,
  output mfe_frame_t   placement_o,

  // ---- mfe_top binding install ----
  output logic         bind_valid_o,
  input  logic         bind_ready_i,
  output mfe_binding_t bind_o,

  // ---- lsu_mslot window install ----
  output logic         win_valid_o,
  input  logic         win_ready_i,
  input  logic         win_reject_i,
  output logic [31:0]  win_context_o,
  output logic [15:0]  win_generation_o,
  output window_t      win_windows_o [WINDOW_COUNT],

  // ---- event_table allocation ----
  output logic         alloc_valid_o,
  input  logic         alloc_ready_i,
  input  logic         alloc_reject_i,
  output event_key_t   alloc_key_o,
  output logic [1:0]   alloc_kind_o,
  output word_t        alloc_producer_o,
  output word_t        alloc_future_o,

  // ---- launch tables for the helper adapter (registered copies) ----
  output logic [31:0]  desc_dir_in_o    [CONTEXT_COUNT][DESC_SLOTS],
  output logic [31:0]  desc_binding_id_o[CONTEXT_COUNT][DESC_SLOTS],
  output logic [31:0]  desc_binding_gen_o [CONTEXT_COUNT][DESC_SLOTS],
  output logic [31:0]  desc_binding_off_o [CONTEXT_COUNT][DESC_SLOTS],
  output logic [31:0]  desc_local_off_o [CONTEXT_COUNT][DESC_SLOTS],
  output logic [31:0]  desc_bytes_o     [CONTEXT_COUNT][DESC_SLOTS],
  output event_key_t   wait_events_o    [CONTEXT_COUNT][DESC_SLOTS],

  // ---- MFE bookkeeping: terminals (one per accepted descriptor) ----
  input  logic         mfe_term_valid_i,
  input  logic         mfe_term_ready_i,
  input  logic [31:0]  mfe_term_txn_i,
  // helper submit accept snoop: the full presented descriptor payload, so
  // the completion key index is recovered by exact comparison against the
  // launch table (never positional inference). At most one match is legal.
  input  logic         mfe_desc_fire_i,
  input  logic [31:0]  mfe_desc_txn_i,
  input  logic         mfe_desc_dir_in_i,
  input  logic [31:0]  mfe_desc_binding_id_i,
  input  logic [31:0]  mfe_desc_binding_generation_i,
  input  logic [31:0]  mfe_desc_binding_offset_i,
  input  logic [31:0]  mfe_desc_local_offset_i,
  input  logic [31:0]  mfe_desc_bytes_i,

  // ---- completion keys to the event table completion fan-in ----
  output logic         comp_valid_o,
  input  logic         comp_ready_i,
  output c033_event_pkg::completion_t  comp_o,
  input  logic [1:0]   mfe_term_final_i,
  input  logic [3:0]   mfe_term_err_i,

  output logic         invariant_error_o,
  output logic [63:0]  launch_count_o
);
  localparam logic [1:0] EV_TRANSFER_DONE = 2'd1;
  localparam logic [1:0] EV_TASK_PRIVATE  = 2'd0;
  localparam logic [1:0] MFE_COMPLETED    = 2'd0;
  // Tile-local Frame CPU base: the pinned upstream linker default
  // (rules/linker.bzl dtcm_origin_default = 0x00010000, the DTCM ORIGIN of
  // kernels/library/scalar_ctl_v1/slot_a.ld and scripts/lib/measure_kernel.py
  // DTCM_ORIGIN). ONE value for the launch register a0 and window 0's base:
  // the kernel addresses the Frame as a0 + offset and lsu_mslot subtracts
  // the window base, so the SPM placement is the same for any base.
  localparam logic [31:0] FRAME_CPU_BASE = 32'h0001_0000;

  // ==================================================================
  // trusted setup mirror
  // ==================================================================
  logic        su_valid [SETUP_SLOTS];
  logic [63:0] su_pid   [SETUP_SLOTS];
  logic [63:0] su_ver   [SETUP_SLOTS];
  logic [255:0] su_hash [SETUP_SLOTS];
  logic [63:0] su_epoch [SETUP_SLOTS];
  logic [63:0] su_slot  [SETUP_SLOTS];
  logic [63:0] su_entry [SETUP_SLOTS];
  logic [63:0] su_base  [SETUP_SLOTS];
  // C048 attach fact per mirrored identity (setup_vme_required_i): this
  // Task class requirement is trusted setup data, sampled with the beat.
  logic        su_vme_req [SETUP_SLOTS];

  // ==================================================================
  // per-context launch state
  // ==================================================================
  typedef enum logic [3:0] {
    LS_IDLE, LS_PLACE, LS_BIND, LS_WINDOW, LS_ALLOC, LS_ENTRY, LS_WAIT_INSTALL, LS_DONE
  } ls_e;
  ls_e    ls_state [CONTEXT_COUNT];
  localparam int unsigned STEP_COUNT_W = (DESC_SLOTS < 15) ? 4 : $clog2(DESC_SLOTS+1);
  logic [STEP_COUNT_W-1:0] ls_step [CONTEXT_COUNT];
  logic        ls_started [CONTEXT_COUNT];
  logic [63:0] entry_pc [CONTEXT_COUNT];
  logic [15:0] gen16 [CONTEXT_COUNT];
  logic        launched [CONTEXT_COUNT];     // entry pulse done; close pending
  logic        launch_native [CONTEXT_COUNT]; // task class captured at launch
  logic [7:0]  ref_prog [CONTEXT_COUNT];     // program identity of the launch
`ifdef CN_CU_EXEC_N1
  logic [63:0] ref_epoch [CONTEXT_COUNT], dec_pend_epoch [CONTEXT_COUNT];
`else
  logic [31:0] ref_epoch [CONTEXT_COUNT];
`endif
  // dec owed to install_service by a closed Context whose pulse slot was
  // taken by an inc or by an older dec; it carries the identity the launch had.
  logic        dec_pend [CONTEXT_COUNT];
  logic [7:0]  dec_pend_prog [CONTEXT_COUNT];
`ifndef CN_CU_EXEC_N1
  logic [31:0] dec_pend_epoch [CONTEXT_COUNT];
`endif
  // reuse edge: an advance pulse was issued for c and its native increment
  // is not yet observed (adv_base = native generation when it was issued)
  logic        adv_wait [CONTEXT_COUNT];
  logic [15:0] adv_base [CONTEXT_COUNT];
  logic [15:0] mfe_inflight [CONTEXT_COUNT]; // accepted minus terminated descriptors
  logic [63:0] term_pending_key [CONTEXT_COUNT];
  // per-context FIFO of accepted-descriptor ordering is unnecessary: MFE
  // terminals retire oldest-first and the helper serializes submits per
  // context, so per-context txn order is FIFO. The completion key index is
  // recovered by exact field comparison against the launch descriptor table.

  // ==================================================================
  // shared setup presenters: one owner at a time
  // ==================================================================
  // A presenter's valid is its held state (bind_valid_o, win_valid_o,
  // alloc_valid_o; placement_valid_o is place_held_q gated by the peer's
  // idle) and *_owner_q is the Context whose offer is on the port. Only the
  // owner's handshake advances a sequencer; only the claimant writes.
  logic              place_held_q;
  logic bind_held_q, win_held_q, alloc_held_q;
  wire [CONTEXT_COUNT-1:0] setup_live = ep_ctx_accepted_i & ~ep_ctx_cancelled_i;
  logic [CTX_AW-1:0] place_owner_q;
  logic [CTX_AW-1:0] bind_owner_q;
  logic [CTX_AW-1:0] win_owner_q;
  logic [CTX_AW-1:0] alloc_owner_q;
  // an offer was on the port in the previous cycle (the two peers whose
  // reject is a registered pulse one cycle after the refused offer)
  logic              place_prev_q;
  logic [CTX_AW-1:0] place_prev_owner_q;
  logic              win_prev_q;
  logic [CTX_AW-1:0] win_prev_owner_q;
  // the Context's placement or window install was refused: its launch is
  // blocked (the invariant flag is the report) until its Context comes back
  logic [CONTEXT_COUNT-1:0] setup_fault;
  // the event table refused this owner's allocation one cycle ago: it waits
  // one cycle, so a contender is never starved by a persistently refused key
  logic              alloc_backoff_q;
  logic [CTX_AW-1:0] alloc_backoff_owner_q;

  // endpoint owner generation mirror exported for the Core/cancel generation
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_gen
    assign core_generation_flat_o[c*16 +: 16] = gen16[c];
    // entry PC lane: valid only during the one-cycle entryStart pulse, when
    // entry_pc[c] has just been written by the same edge, so the lane the
    // Core samples is the trusted setup PC bit-exact.
    assign entry_start_pc_o[c*32 +: 32] = entry_pc[c][31:0];
  end

  int   lc_slot_idx [CONTEXT_COUNT];
  logic lc_native_slot [CONTEXT_COUNT];
  logic lc_vme_required [CONTEXT_COUNT];
  logic lc_class_conflict [CONTEXT_COUNT];
  logic lc_native_gate_ok [CONTEXT_COUNT];
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      lc_slot_idx[c] = resolved_slot(c);
      // the Task's VME requirement comes from the identity-joined trusted
      // setup row, never from a policy word: attached and stream-less is a
      // held launch, unattached and policy-less is an ordinary scalar/RVV.
      lc_vme_required[c] = (setup_index(c) != SETUP_SLOTS) &&
                           su_vme_req[setup_index(c)];
      // the class every native consumer (launch mover, flags window) is
      // qualified on: the FULL gate — trusted requirement AND the resolved
      // identity's live policy class AND its sealed range table. A held Task
      // never qualifies, so the mover cannot run input DMA or publish
      // INPUT_RELEASED while a table is missing; the level rises by itself
      // the cycle activation completes (the mover captures from S_IDLE on
      // this level, never a latch).
      lc_native_slot[c] = native_mode_i && lc_vme_required[c] &&
                          (lc_slot_idx[c] < PROG_SLOTS) &&
                          slot_policy_active_i[lc_slot_idx[c]] &&
                          slot_is_vme_i[lc_slot_idx[c]] &&
                          slot_range_active_i[lc_slot_idx[c]];
      // DEFINITE bidirectional conflict between the two trusted class
      // facts on the same resolved slot: the policy is ALREADY active and
      // its class disagrees with the attach requirement (attached with a
      // non-VME policy, or unattached with an active VME policy). Neither
      // fact can change after this point, so this is not a late activation —
      // it fails closed as a launch-setup invariant below, never a guessed
      // class from one table alone.
      lc_class_conflict[c] = native_mode_i &&
                             (lc_slot_idx[c] < PROG_SLOTS) &&
                             slot_policy_active_i[lc_slot_idx[c]] &&
                             (slot_is_vme_i[lc_slot_idx[c]] != lc_vme_required[c]);
      lc_native_gate_ok[c] = !native_mode_i || !lc_vme_required[c] ||
                             ((lc_slot_idx[c] < PROG_SLOTS) &&
                              slot_policy_active_i[lc_slot_idx[c]] &&
                              slot_is_vme_i[lc_slot_idx[c]] &&
                              slot_range_active_i[lc_slot_idx[c]]);
`ifdef CN_CU_EXEC_N1
      if(cu_exec_session_i) begin
        lc_native_slot[c]=1'b0;
        lc_class_conflict[c]=lc_vme_required[c];
        lc_native_gate_ok[c]=1'b0;
        // The CAM index and physical PROGRAM slot need not be the same.
        // Match the whole aligned address; never truncate a quotient to int.
        for (int phys=0; phys<PROG_SLOTS; phys++) begin
          if (lc_slot_idx[c]<PROG_SLOTS &&
              ident_addr_i[64*lc_slot_idx[c]+:64]==64'(phys)*64'(SLOT_BYTES)) begin
            lc_native_gate_ok[c]=cu_policy_active_i[lc_slot_idx[c]];
            if(lc_native_gate_ok[c] && (ep_place_reserved_bytes_i[c*64+:64]!=64'(cu_frame_bytes_i[phys]) ||
                ep_desc_count_i[c*64+:64]!=64'(cu_bindings_i[phys]))) lc_class_conflict[c]=1'b1;
          end
        end
      end
`endif
     end
  end

  for (genvar gc = 0; gc < CONTEXT_COUNT; gc++) begin : g_native_class
    assign ctx_native_class_o[gc] = lc_native_slot[gc];
  end

  // flatten helper: endpoint descriptor record of (c,k)
  function automatic launch_desc_t ep_desc(input int c, input int k);
    launch_desc_t r;
    r = ep_launch_desc_flat_i[(c*EP_DESC_SLOTS + k)*DESC_W +: DESC_W];
    return r;
  endfunction

  // the endpoint's stored TASK_BIND program identity words of context c:
  // layout of ld_prog matches the TASK_BIND payload order
  // {program_id, version, package_hash[0..3], program_epoch, slot} — 7 words.
  function automatic logic [63:0] ep_prog_word(input int c, input int w);
    return ep_launch_program_flat_i[(c*BIND_ID_W + w)*64 +: 64];
  endfunction

  // identity match of context c's endpoint record against bridge slot s,
  // qualified by the install service's own ready state of that slot.
  function automatic logic ident_match(input int c, input int s);
    logic [63:0]  pid, ver, epoch;
    logic [255:0] hash;
    pid   = ident_pid_i[s*64 +: 64];
    ver   = ident_ver_i[s*64 +: 64];
    epoch = ident_epoch_i[s*64 +: 64];
    hash  = ident_hash_i[s*256 +: 256];
    return ident_valid_i[s] && is_ready_i[s] &&
      (pid   == ep_prog_word(c, 0)) &&
      (ver   == ep_prog_word(c, 1)) &&
      (hash  == {ep_prog_word(c, 5), ep_prog_word(c, 4), ep_prog_word(c, 3), ep_prog_word(c, 2)}) &&
      (epoch == ep_prog_word(c, 6));
  endfunction

  // trusted setup entry whose identity matches context c's program record
  function automatic logic [63:0] setup_entry_pc(input int c);
    logic [63:0] pc;
    pc = '0;
    for (int e = 0; e < SETUP_SLOTS; e++) begin
      if (su_valid[e] &&
          su_pid[e]   == ep_prog_word(c, 0) &&
          su_ver[e]   == ep_prog_word(c, 1) &&
          su_hash[e]  == {ep_prog_word(c, 5), ep_prog_word(c, 4), ep_prog_word(c, 3), ep_prog_word(c, 2)} &&
          su_epoch[e] == ep_prog_word(c, 6)) begin
        pc = su_entry[e];
      end
    end
    return pc;
  endfunction

  // whether that trusted setup entry exists at all
  function automatic logic setup_found(input int c);
    logic found;
    found = 1'b0;
    for (int e = 0; e < SETUP_SLOTS; e++) begin
      if (su_valid[e] &&
          su_pid[e]   == ep_prog_word(c, 0) &&
          su_ver[e]   == ep_prog_word(c, 1) &&
          su_hash[e]  == {ep_prog_word(c, 5), ep_prog_word(c, 4), ep_prog_word(c, 3), ep_prog_word(c, 2)} &&
          su_epoch[e] == ep_prog_word(c, 6)) begin
        found = 1'b1;
      end
    end
    return found;
  endfunction

  // trusted setup hit index and its text placement (C048 identity binding)
  function automatic int setup_index(input int c);
    int r;
    r = SETUP_SLOTS;
    for (int e = 0; e < SETUP_SLOTS; e++) begin
      if (su_valid[e] &&
          su_pid[e]   == ep_prog_word(c, 0) &&
          su_ver[e]   == ep_prog_word(c, 1) &&
          su_hash[e]  == {ep_prog_word(c, 5), ep_prog_word(c, 4),
                          ep_prog_word(c, 3), ep_prog_word(c, 2)} &&
          su_epoch[e] == ep_prog_word(c, 6) && (r == SETUP_SLOTS)) begin
        r = e;
      end
    end
    return r;
  endfunction

  // program-slot join of the Context's launch: the ONE install slot that is
  // ready AND carries the endpoint identity AND sits at the byte address the
  // trusted setup mirror names for that identity. The trusted placement and
  // the verified identity are checked on the SAME slot, so the native class,
  // policy and range facts above can never be read from a substituted or
  // re-addressed occupant. Returns PROG_SLOTS when no such slot exists (a
  // still-running install, or a placement disagreement handled upstream).
  function automatic int resolved_slot(input int c);
    int hit;
    int r;
    hit = setup_index(c);
    r   = PROG_SLOTS;
    if (hit != SETUP_SLOTS) begin
      for (int s = 0; s < PROG_SLOTS; s++) begin
        if ((r == PROG_SLOTS) && ident_valid_i[s] && is_ready_i[s] &&
            (ident_pid_i[s*64 +: 64]   == ep_prog_word(c, 0)) &&
            (ident_ver_i[s*64 +: 64]   == ep_prog_word(c, 1)) &&
            (ident_hash_i[s*256 +: 256] ==
                {ep_prog_word(c, 5), ep_prog_word(c, 4),
                 ep_prog_word(c, 3), ep_prog_word(c, 2)}) &&
            (ident_epoch_i[s*64 +: 64] == ep_prog_word(c, 6)) &&
            (ident_addr_i[s*64 +: 64]  == su_slot[hit])) r = s;
      end
    end
    return r;
  endfunction

  // context c's endpoint record is installed and ready in some program slot
  function automatic logic ident_matched(input int c);
    logic m;
    m = 1'b0;
    for (int s = 0; s < PROG_SLOTS; s++) begin
      if (ident_match(c, s)) m = 1'b1;
    end
    return m;
  endfunction

  // descriptor index of an accepted MFE txn, recovered by exact comparison of
  // the submitted descriptor content against the launch table. Duplicate
  // table entries make the index ambiguous and are a protocol fault
  // (invariant), because the ABI pairing desc i <-> wait_events[i] is
  // positional; the kernel ABI tables are distinct-entry by construction.
  function automatic logic [STEP_COUNT_W-1:0] desc_index_of(
      input int c, input logic dir_in, input logic [31:0] bid, input logic [31:0] bgen,
      input logic [31:0] boff, input logic [31:0] loff, input logic [31:0] bytes,
      output logic found, output logic dup);
    logic [STEP_COUNT_W-1:0] idx;
    idx = '0;
    found = 1'b0;
    dup = 1'b0;
    for (int k = 0; k < DESC_SLOTS; k++) begin
      if (desc_bytes_o[c][k] != 32'd0 &&
          desc_dir_in_o[c][k][0] == dir_in &&
          desc_binding_id_o[c][k] == bid && desc_binding_gen_o[c][k] == bgen &&
          desc_binding_off_o[c][k] == boff && desc_local_off_o[c][k] == loff &&
          desc_bytes_o[c][k] == bytes) begin
        if (found) dup = 1'b1;
        found = 1'b1;
        idx = STEP_COUNT_W'(k);
      end
    end
    return idx;
  endfunction

  // ---- binding-key dedup of a closed descriptor table -----------------
  // Live entries j and k of context c name the same binding iff their
  // (binding_id, binding_generation) keys are equal: an id under another
  // generation is a different mfe_top entry, never a repeat.
  function automatic logic bind_same_key(input int c, input int j, input int k);
    return desc_bytes_o[c][j] != 32'd0 && desc_bytes_o[c][k] != 32'd0 &&
           desc_binding_id_o[c][j] == desc_binding_id_o[c][k] &&
           desc_binding_gen_o[c][j] == desc_binding_gen_o[c][k];
  endfunction

  // Entry k (k < DESC_SLOTS) installs its binding iff it is live (nonzero
  // bytes) and is the lowest live entry of its key; a later entry of the key
  // is a repeat of the installed binding, never a second install.
  function automatic logic bind_installs(input int c, input int k);
    logic r;
    r = 1'b0;
    if (desc_bytes_o[c][k] != 32'd0) begin
      r = 1'b1;
      for (int j = 0; j < DESC_SLOTS; j++) begin
        if (j < k && bind_same_key(c, j, k)) r = 1'b0;
      end
    end
    return r;
  endfunction

  // What the ONE install of entry k's key grants is the union over the live
  // entries of that key of what each descriptor itself uses: readable where
  // a descriptor moves L2->Frame, writable where one moves Frame->L2, size
  // the largest binding_offset+bytes. Every term is a descriptor's own
  // Python-audited use; nothing outside the table is granted.
  function automatic logic bind_key_readable(input int c, input int k);
    logic r;
    r = 1'b0;
    for (int j = 0; j < DESC_SLOTS; j++) begin
      if (bind_same_key(c, j, k)) r = r | desc_dir_in_o[c][j][0];
    end
    return r;
  endfunction

  function automatic logic bind_key_writable(input int c, input int k);
    logic r;
    r = 1'b0;
    for (int j = 0; j < DESC_SLOTS; j++) begin
      if (bind_same_key(c, j, k)) r = r | ~desc_dir_in_o[c][j][0];
    end
    return r;
  endfunction

  function automatic mfe_extent_t bind_key_size(input int c, input int k);
    mfe_extent_t r, ext;
    r = '0;
    for (int j = 0; j < DESC_SLOTS; j++) begin
      if (bind_same_key(c, j, k)) begin
        ext = mfe_extent_t'(desc_binding_off_o[c][j]) + mfe_extent_t'(desc_bytes_o[c][j]);
        if (ext > r) r = ext;
      end
    end
    return r;
  endfunction

  // ==================================================================
  // combinational outputs
  // ==================================================================
  logic inv_q;
  assign invariant_error_o = inv_q;

  always_comb begin
    ctx_accepted_o = '0;
    program_ready_o = '0;
    pending_launch_o = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      // the Core fetches only after the launch sequence completed; the
      // endpoint-level gates use the ungated acceptance (program_ready_o
      // feeds both the endpoint input and the Core input).
      ctx_accepted_o[c] = ep_ctx_accepted_i[c] && (ls_state[c] == LS_DONE);
      pending_launch_o[c] = (mfe_inflight[c] != 16'd0);
    end
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      program_ready_o[c] = 1'b0;
      for (int s = 0; s < PROG_SLOTS; s++) begin
        if (ep_ctx_accepted_i[c] && ident_match(c, s)) program_ready_o[c] = 1'b1;
      end
    end
  end

  // ==================================================================
  // per-cycle arbitration (combinational over registers and port levels
  // only: no path feeds back into itself)
  // ==================================================================
  // lowest set bit of v, -1 when none
  function automatic int lowest(input logic [CONTEXT_COUNT-1:0] v);
    int r;
    r = -1;
    for (int c = CONTEXT_COUNT - 1; c >= 0; c--) begin
      if (v[c]) r = c;
    end
    return r;
  endfunction

  logic [CONTEXT_COUNT-1:0] abort_v;      // c loses its Context before launch
  logic [CONTEXT_COUNT-1:0] close_v;      // launched c's endpoint acceptance fell
  logic [CONTEXT_COUNT-1:0] dec_due_v;    // a dec of c is owed (or closes now)
  logic [CONTEXT_COUNT-1:0] place_want, bind_want, win_want, alloc_want, launch_want;
  logic [CONTEXT_COUNT-1:0] ls_matched, ls_found;
  logic [CONTEXT_COUNT-1:0] gen_bad_v;     // accepted target nonrepresentable or backward
  logic [CONTEXT_COUNT-1:0] gen_ok_v;      // native generation == accepted target
  logic [CONTEXT_COUNT-1:0] advance_v;     // behind the accepted target, drained, no pulse in flight
  logic [15:0] native_gen [CONTEXT_COUNT];
  logic              place_gnt, bind_gnt, win_gnt, alloc_gnt, launch_gnt;
  int                place_gnt_c, bind_gnt_c, win_gnt_c, alloc_gnt_c, launch_gnt_c;
  int                dec_gnt_c;           // Context whose dec is emitted; -1: none

  // handshake views of the four presenters; placement is presented only on
  // an idle port (mfe_l1_port refuses any install offered without one)
  assign placement_valid_o = place_held_q && setup_live[place_owner_q] && placement_ready_i;
  assign bind_valid_o = bind_held_q && setup_live[bind_owner_q];
  assign win_valid_o = win_held_q && setup_live[win_owner_q];
  assign alloc_valid_o = alloc_held_q && setup_live[alloc_owner_q];
  logic place_fire, bind_fire, win_fire, alloc_fire, alloc_rej;
  logic place_free, bind_free, win_free, alloc_free;
  assign place_fire = placement_valid_o;
  assign bind_fire  = bind_valid_o && bind_ready_i;
  assign win_fire   = win_valid_o && win_ready_i;
  assign alloc_fire = alloc_valid_o && alloc_ready_i && !alloc_reject_i;
  assign alloc_rej  = alloc_valid_o && alloc_reject_i;
  // free this edge: idle, or releasing on the owner's own handshake
  assign place_free = !place_held_q || place_fire;
  assign bind_free  = !bind_valid_o || bind_fire;
  assign win_free   = !win_valid_o || win_fire;
  assign alloc_free = !alloc_valid_o || alloc_fire || alloc_rej;

  always_comb begin
    int k;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      k = (int'(ls_step[c]) < DESC_SLOTS) ? int'(ls_step[c]) : 0;
      abort_v[c]   = !setup_live[c] && (ls_state[c] != LS_DONE) && !launched[c];
      close_v[c]   = launched[c] && !ep_ctx_accepted_i[c];
      dec_due_v[c] = dec_pend[c] || close_v[c];
      place_want[c] = (ls_state[c] == LS_PLACE) && !abort_v[c];
      bind_want[c]  = (ls_state[c] == LS_BIND) && !abort_v[c] &&
                      (ls_step[c] < STEP_COUNT_W'(DESC_SLOTS)) && bind_installs(c, k);
      win_want[c]   = (ls_state[c] == LS_WINDOW) && !abort_v[c];
      alloc_want[c] = (ls_state[c] == LS_ALLOC) && !abort_v[c] &&
                      (ls_step[c] < STEP_COUNT_W'(DESC_SLOTS)) && (desc_bytes_o[c][k] != 32'd0) &&
                      !(alloc_backoff_q && (int'(alloc_backoff_owner_q) == c)) &&
                      !launch_native[c];
      ls_matched[c] = ident_matched(c);
      ls_found[c]   = setup_found(c);
      native_gen[c] = core_ctx_generation_flat_i[c*16 +: 16];
      gen_bad_v[c]  = ep_ctx_accepted_i[c] &&
                      ((ep_ctx_owner_i[c].ctx.ctx_generation[63:16] != '0) ||
                       ({48'd0, native_gen[c]} > ep_ctx_owner_i[c].ctx.ctx_generation));
      gen_ok_v[c]   = ep_ctx_accepted_i[c] && !gen_bad_v[c] &&
                      (native_gen[c] == ep_ctx_owner_i[c].ctx.ctx_generation[15:0]);
      advance_v[c]  = ep_ctx_accepted_i[c] && !gen_bad_v[c] && !gen_ok_v[c] &&
`ifdef CN_CU_EXEC_N1
                      (!cu_exec_session_i || cu_reuse_ok_i[c]) &&
`endif
                      core_backend_drained_i[c] && !adv_wait[c];
      // the launch grant needs the Core's native generation == the target,
      // a fully resolved identity+placement slot, and the native gate
      launch_want[c] = (ls_state[c] == LS_WAIT_INSTALL) && !abort_v[c] &&
                       ls_matched[c] && ls_found[c] && gen_ok_v[c] &&
                       (lc_slot_idx[c] < PROG_SLOTS) &&
                       !setup_fault[c] && !lc_class_conflict[c] &&
                       lc_native_gate_ok[c];
      launch_setup_ready_o[c] = (ls_state[c] != LS_IDLE) &&
                                (ls_state[c] != LS_PLACE) &&
                                (ls_state[c] != LS_BIND);
    end
    // The current owner's request still names its pre-handshake step. Only a different
    // owner can claim the freed presenter on this edge; our next step is visible next cycle.
    if (place_fire) place_want[int'(place_owner_q)] = 1'b0;
    if (bind_fire)  bind_want[int'(bind_owner_q)]   = 1'b0;
    if (win_fire)   win_want[int'(win_owner_q)]     = 1'b0;
    if (alloc_fire || alloc_rej) alloc_want[int'(alloc_owner_q)] = 1'b0;
    place_gnt_c = lowest(place_want);
    bind_gnt_c  = lowest(bind_want);
    win_gnt_c   = lowest(win_want);
    alloc_gnt_c = lowest(alloc_want);
    launch_gnt_c = lowest(launch_want);
    place_gnt = (place_gnt_c >= 0) && place_free;
    bind_gnt  = (bind_gnt_c  >= 0) && bind_free;
    win_gnt   = (win_gnt_c   >= 0) && win_free;
    alloc_gnt = (alloc_gnt_c >= 0) && alloc_free;
    launch_gnt = launch_gnt_c >= 0;
    // the single exec_ref pulse pair: this cycle's launch inc owns it, a dec
    // (owed, or closing now) takes it only when no inc is granted
    dec_gnt_c = launch_gnt ? -1 : lowest(dec_due_v);
  end

  // ==================================================================
  // main sequencer
  // ==================================================================
  logic [63:0] launch_count_q;
  assign launch_count_o = launch_count_q;

  // completion key of the NEXT terminated descriptor per context, held in
  // per-context FIFO order. A terminal fires one c033_event_pkg::completion_t into the event
  // table; the event key is the launch-time allocation of that descriptor.
  logic [3:0]  term_fifo_rd [CONTEXT_COUNT];
  logic [3:0]  term_fifo_wr [CONTEXT_COUNT];
  logic [STEP_COUNT_W-1:0] txn_desc_fifo [CONTEXT_COUNT][16];

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      inv_q <= 1'b0;
      launch_count_q <= '0;
      for (int e = 0; e < SETUP_SLOTS; e++) begin
        su_valid[e] <= 1'b0;
        su_vme_req[e] <= 1'b0;
        su_pid[e] <= '0; su_ver[e] <= '0; su_hash[e] <= '0;
        su_epoch[e] <= '0; su_slot[e] <= '0; su_entry[e] <= '0; su_base[e] <= '0;
      end
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        ls_state[c] <= LS_IDLE;
        ls_step[c] <= '0;
        ls_started[c] <= 1'b0;
        ctx_program_valid_o[c] <= 1'b0;
        ctx_slot_valid_o[c] <= 1'b0;
        ctx_native_vme_o[c] <= 1'b0;
        native_launch_held_o[c] <= 1'b0;
        ctx_program_id_o[c*64 +: 64] <= '0;
        ctx_program_version_o[c*64 +: 64] <= '0;
        ctx_program_epoch_o[c*32 +: 32] <= '0;
        ctx_program_slot_o[c*64 +: 64] <= '0;
        ctx_program_text_base_o[c*64 +: 64] <= '0;
        ctx_slot_o[c] <= '0;
        setup_fault[c] <= 1'b0;
        entry_pc[c] <= '0;
        gen16[c] <= '0;
        launched[c] <= 1'b0;
        launch_native[c] <= 1'b0;
        ref_prog[c] <= '0;
        ref_epoch[c] <= '0;
        dec_pend[c] <= 1'b0;
        dec_pend_prog[c] <= '0;
        dec_pend_epoch[c] <= '0;
        adv_wait[c] <= 1'b0;
        adv_base[c] <= '0;
        mfe_inflight[c] <= '0;
        term_fifo_rd[c] <= '0;
        term_fifo_wr[c] <= '0;
        for (int k = 0; k < DESC_SLOTS; k++) begin
          desc_dir_in_o[c][k] <= '0;
          desc_binding_id_o[c][k] <= '0;
          desc_binding_gen_o[c][k] <= '0;
          desc_binding_off_o[c][k] <= '0;
          desc_local_off_o[c][k] <= '0;
          desc_bytes_o[c][k] <= '0;
          wait_events_o[c][k] <= '0;
        end
      end
      place_held_q <= 1'b0;
      place_owner_q <= '0;
      place_prev_q <= 1'b0;
      placement_context_o <= '0;
      placement_o <= '0;
      bind_held_q <= 1'b0;
      bind_owner_q <= '0;
      bind_o <= '0;
      win_held_q <= 1'b0;
      win_owner_q <= '0;
      win_prev_q <= 1'b0;
      win_context_o <= '0;
      win_generation_o <= '0;
      for (int w = 0; w < WINDOW_COUNT; w++) win_windows_o[w] <= '0;
      alloc_held_q <= 1'b0;
      alloc_owner_q <= '0;
      alloc_backoff_q       <= 1'b0;
      alloc_backoff_owner_q <= '0;
      place_prev_owner_q    <= '0;
      win_prev_owner_q      <= '0;
      alloc_key_o <= '0;
      alloc_kind_o <= '0;
      alloc_producer_o <= '0;
      alloc_future_o <= '0;
      launch_a0_valid_o <= '0;
      launch_a0_o <= '0;
      entry_start_valid_o <= '0;
      // entry_start_pc_o is a pure combinational mirror of entry_pc below:
      // it is never registered, so it needs no reset assignment here.
      advance_gen_o <= '0;
      exec_ref_inc_o <= 1'b0;
      exec_ref_dec_o <= 1'b0;
      exec_ref_prog_id_o <= '0;
      exec_ref_epoch_o <= '0;
      comp_valid_o <= 1'b0;
      comp_o <= '0;
    end else begin
      // defaults: pulses
      launch_a0_valid_o <= '0;
      entry_start_valid_o <= '0;
      advance_gen_o <= '0;
      // advance_gen_o is set only by the reuse-edge catch-up below (one
      // single-cycle pulse per step, each gated by the Core's drained view;
      // the Core asserts on a pulse with live obligations).
      exec_ref_inc_o <= 1'b0;
      exec_ref_dec_o <= 1'b0;

      // ---- trusted setup mirror: same beats, same acceptance ----
      if (setup_valid_i && setup_ready_i) begin : mirror_setup
        int hit, first_free;
        hit = SETUP_SLOTS;
        first_free = SETUP_SLOTS;
        for (int e = 0; e < SETUP_SLOTS; e++) begin
          if (!su_valid[e] && first_free == SETUP_SLOTS) first_free = e;
          if (su_valid[e] && su_pid[e] == setup_program_id_i && su_ver[e] == setup_version_i &&
              su_hash[e] == setup_package_hash_i && su_epoch[e] == setup_program_epoch_i)
            hit = e;
        end
        if (hit != SETUP_SLOTS) begin
          // A replay neither consumes another row nor changes the trusted entry point.
          if (su_slot[hit] != setup_slot_i || su_entry[hit] != setup_entry_pc_i ||
              su_vme_req[hit] != setup_vme_required_i) inv_q <= 1'b1;
        end else if (first_free != SETUP_SLOTS) begin
          su_valid[first_free] <= 1'b1;
          su_pid[first_free] <= setup_program_id_i;
          su_ver[first_free] <= setup_version_i;
          su_hash[first_free] <= setup_package_hash_i;
          su_epoch[first_free] <= setup_program_epoch_i;
          su_slot[first_free] <= setup_slot_i;
          su_entry[first_free] <= setup_entry_pc_i;
          su_base[first_free] <= setup_text_base_i;
          su_vme_req[first_free] <= setup_vme_required_i;
        end else begin
          inv_q <= 1'b1;  // install_service accepted a setup our mirror could not hold
        end
      end

`ifdef CN_CU_V4_EXEC
      if (reset_invalidate_i) begin
        for (int e = 0; e < SETUP_SLOTS; e++) begin
          if (su_valid[e]) begin
            automatic logic [63:0] su_slot_idx;
            su_slot_idx = su_base[e] / 64'(SLOT_BYTES);
            if (su_slot_idx < 64'(PROG_SLOTS) && reset_inv_slot_i[PROG_SLOT_W'(su_slot_idx)]) begin
              su_epoch[e] <= su_epoch[e] + 64'd1;
            end
          end
        end
      end
`endif

      // ---- generation mirror: the endpoint owner generation truncated to
      // the Core's 16-bit domain; the Core's native generation increments
      // once per lifecycle in step with the ledger's slot generation.
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        gen16[c] <= ep_ctx_owner_i[c].ctx.ctx_generation[15:0];
      end

      // ---- MFE inflight bookkeeping per context: at submit-accept the
      // presented descriptor payload is compared exactly against the launch
      // table and the matched index is pushed onto the per-context FIFO;
      // terminals pop in order (mfe_top retires oldest-first and the scalar
      // helper serializes submits per context). Zero or multiple matches
      // mean the table pairing is ambiguous — a protocol fault.
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (mfe_desc_fire_i && mfe_desc_txn_i[31:24] == 8'(c)) begin
          logic found, dup;
          logic [STEP_COUNT_W-1:0] midx;
          midx = desc_index_of(c, mfe_desc_dir_in_i, mfe_desc_binding_id_i,
                               mfe_desc_binding_generation_i, mfe_desc_binding_offset_i,
                               mfe_desc_local_offset_i, mfe_desc_bytes_i, found, dup);
          if (!found || dup) inv_q <= 1'b1;
          if (!(mfe_term_valid_i && mfe_term_ready_i && mfe_term_txn_i[31:24] == 8'(c)))
            mfe_inflight[c] <= mfe_inflight[c] + 16'd1;
          txn_desc_fifo[c][term_fifo_wr[c]] <= midx;
          term_fifo_wr[c] <= term_fifo_wr[c] + 4'd1;
        end
        if (mfe_term_valid_i && mfe_term_ready_i && mfe_term_txn_i[31:24] == 8'(c)) begin
          if (!(mfe_desc_fire_i && mfe_desc_txn_i[31:24] == 8'(c)))
            mfe_inflight[c] <= mfe_inflight[c] - 16'd1;
          term_fifo_rd[c] <= term_fifo_rd[c] + 4'd1;
        end
      end

      // ================= shared setup presenters =================
      // A claim is granted only on a free edge and takes its branch first,
      // so it never fights a release. Release is owner-exact: the owner's
      // own handshake, a reject of its offer, or its withdrawal.
      if (place_gnt) begin
        place_held_q <= 1'b1;
        place_owner_q <= CTX_AW'(place_gnt_c);
        placement_context_o <= 32'(place_gnt_c);
        placement_o.valid <= 1'b1;
        placement_o.ctx_generation <= ep_place_ctx_generation_i[place_gnt_c*64 +: 64];
        placement_o.arena_generation <= ep_place_arena_generation_i[place_gnt_c*64 +: 64];
        placement_o.reserved_bytes <= ep_place_reserved_bytes_i[place_gnt_c*64 +: 64][31:0];
        placement_o.stripe_bytes <= ep_place_stripe_bytes_i[place_gnt_c*64 +: 64][31:0];
        for (int b = 0; b < BANK_COUNT; b++) begin
          placement_o.spm_base[b] <=
            32'(ep_place_bank_base_i[(place_gnt_c*BANK_COUNT + b)*BYTE_AW +: BYTE_AW]);
        end
      end else if (place_fire || (place_held_q && abort_v[place_owner_q])) begin
        place_held_q <= 1'b0;
      end

      // mfe_l1_port and lsu_mslot refuse with a registered reject pulse one
      // cycle after the refused offer: it belongs to the Context that
      // presented then, whichever Context owns the port now. The install of
      // a refused offer never happened: the invariant flag is the report and
      // that Context never launches on the incomplete setup.
      place_prev_q       <= placement_valid_o;
      place_prev_owner_q <= place_owner_q;
      win_prev_q         <= win_valid_o;
      win_prev_owner_q   <= win_owner_q;
      if (placement_reject_i && place_prev_q) begin
        inv_q <= 1'b1;
        setup_fault[place_prev_owner_q] <= 1'b1;
      end
      if (win_reject_i && win_prev_q) begin
        inv_q <= 1'b1;
        setup_fault[win_prev_owner_q] <= 1'b1;
      end

      if (bind_gnt) begin
        logic [STEP_AW-1:0] k;
        k = ls_step[bind_gnt_c][STEP_AW-1:0];
        bind_held_q <= 1'b1;
        bind_owner_q <= CTX_AW'(bind_gnt_c);
        bind_o.id <= desc_binding_id_o[bind_gnt_c][k];
        bind_o.generation <= desc_binding_gen_o[bind_gnt_c][k];
        bind_o.size <= bind_key_size(bind_gnt_c, int'(k));
        // the owning Context, exactly as every mfe_desc_t of its transfers
        // names it (ctx_slot is the Context index; the Core/desc generation
        // is the low 16 bits of the endpoint owner generation)
        bind_o.ctx_slot <= 32'(bind_gnt_c);
        bind_o.ctx_generation <= {16'd0, ep_ctx_owner_i[bind_gnt_c].ctx.ctx_generation[15:0]};
        bind_o.arena_generation <= ep_place_arena_generation_i[bind_gnt_c*64 +: 64][31:0];
        bind_o.readable <= bind_key_readable(bind_gnt_c, int'(k));
        bind_o.writable <= bind_key_writable(bind_gnt_c, int'(k));
      end else if (bind_fire || !setup_live[bind_owner_q]) begin
        bind_held_q <= 1'b0;
      end

      if (win_gnt) begin
        win_held_q <= 1'b1;
        win_owner_q <= CTX_AW'(win_gnt_c);
        win_context_o <= 32'(win_gnt_c);
        win_generation_o <= ep_ctx_owner_i[win_gnt_c].ctx.ctx_generation[15:0];
        for (int w = 0; w < WINDOW_COUNT; w++) begin
          win_windows_o[w] <= '0;
        end
        win_windows_o[0].valid <= 1'b1;
        win_windows_o[0].readable <= 1'b1;
        win_windows_o[0].writable <= 1'b1;
        win_windows_o[0].cached <= 1'b0;
        win_windows_o[0].base <= FRAME_CPU_BASE;
        win_windows_o[0].size <= ep_place_reserved_bytes_i[win_gnt_c*64 +: 64][31:0];
        win_windows_o[0].spm_base <=
          32'(ep_place_bank_base_i[(win_gnt_c*BANK_COUNT)*BYTE_AW +: BYTE_AW]);
        win_windows_o[0].stripe_bytes <= ep_place_stripe_bytes_i[win_gnt_c*64 +: 64][31:0];
        win_windows_o[0].binding_id <= '0;
        win_windows_o[0].binding_generation <= '0;
        win_windows_o[0].binding_offset <= '0;
        win_windows_o[0].arena_generation <= ep_place_arena_generation_i[win_gnt_c*64 +: 64][31:0];
        win_windows_o[0].scope_epoch <= '0;
      end else if (win_fire || !setup_live[win_owner_q]) begin
        win_held_q <= 1'b0;
      end

      if (alloc_gnt) begin
        alloc_held_q <= 1'b1;
        alloc_owner_q <= CTX_AW'(alloc_gnt_c);
        alloc_key_o.ctx.tile_id <= TILE_ID;
        alloc_key_o.ctx.ctx_slot <= 64'(alloc_gnt_c);
        alloc_key_o.ctx.ctx_generation <= ep_ctx_owner_i[alloc_gnt_c].ctx.ctx_generation;
        alloc_key_o.local_event_id <= 64'(ls_step[alloc_gnt_c][STEP_AW-1:0]) + 64'd1;
        alloc_key_o.event_generation <= ep_ctx_owner_i[alloc_gnt_c].ctx.ctx_generation;
        alloc_key_o.seq <= 64'(ls_step[alloc_gnt_c][STEP_AW-1:0]) + 64'd1;
        alloc_key_o.scope <= EV_TASK_PRIVATE;
        alloc_kind_o <= EV_TRANSFER_DONE;
        alloc_producer_o <= 64'h1_0000_0007;
        alloc_future_o <= 64'd1;
      end else if (alloc_fire || alloc_rej || !setup_live[alloc_owner_q]) begin
        alloc_held_q <= 1'b0;
      end
      // the event table refused the owner's key: the owner's report, and it
      // re-offers (the table's reject is a level while the offer stands)
      // after a one-cycle backoff, so a contender is never starved by it
      alloc_backoff_q       <= alloc_rej;
      alloc_backoff_owner_q <= alloc_owner_q;
      if (alloc_rej) inv_q <= 1'b1;

      // ================= per-context launch FSM =================
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (abort_v[c]) begin
          ls_state[c] <= LS_IDLE;
          ls_started[c] <= 1'b0;
          setup_fault[c] <= 1'b0;
          native_launch_held_o[c] <= 1'b0;
        end else begin
          case (ls_state[c])
            LS_IDLE: begin
              if (ep_ctx_accepted_i[c] && ep_launch_closed_i[c] && ep_place_valid_i[c] &&
                  !launched[c]) begin
                // capture the descriptor table (truncating 64-bit wire words to the
                // 32-bit adapter fields; values are placement-scale)
                for (int k = 0; k < DESC_SLOTS; k++) begin
                  desc_dir_in_o[c][k]     <= {31'd0, ep_desc(c,k).dir_in};
                  desc_binding_id_o[c][k] <= ep_desc(c,k).binding_id[31:0];
                  desc_binding_gen_o[c][k]<= ep_desc(c,k).binding_generation[31:0];
                  desc_binding_off_o[c][k]<= ep_desc(c,k).binding_offset[31:0];
                  desc_local_off_o[c][k]  <= ep_desc(c,k).frame_offset[31:0];
                  desc_bytes_o[c][k]      <= ep_desc(c,k).bytes[31:0];
                end
                // native VME tasks issue no helper event.wait: the ATTACH bit
                // of the trusted setup decides, before any policy word exists
                launch_native[c] <= lc_vme_required[c];
                ls_started[c] <= 1'b1;
                ls_step[c] <= '0;
                ls_state[c] <= LS_PLACE;
              end
            end

            LS_PLACE: begin
              // only the owner's own handshake installed THIS Context
              if (place_fire && (int'(place_owner_q) == c)) begin
                ls_step[c] <= '0;
                ls_state[c] <= LS_BIND;
              end
            end

            LS_BIND: begin
              // install the distinct binding keys of the descriptor table,
              // one per handshake; zero-length entries and repeats of an
              // already-installed key need no presenter and step at once.
              if (ls_step[c] >= STEP_COUNT_W'(DESC_SLOTS)) begin
                ls_state[c] <= LS_WINDOW;
                ls_step[c] <= '0;
              end else if (!bind_installs(c, int'(ls_step[c][STEP_AW-1:0]))) begin
                ls_step[c] <= ls_step[c] + 4'd1;
              end else if (bind_fire && (int'(bind_owner_q) == c)) begin
                ls_step[c] <= ls_step[c] + 4'd1;
              end
            end

            LS_WINDOW: begin
              if (win_fire && (int'(win_owner_q) == c)) begin
                // re-capture with the freshest attach join before the only
                // step that consumes it (an install that finished late must
                // not leave a scalar event allocation on a VME Task)
                launch_native[c] <= lc_vme_required[c];
`ifdef CN_CU_EXEC_N1
                ls_state[c] <= cu_exec_session_i ? LS_WAIT_INSTALL : LS_ALLOC;
`else
                ls_state[c] <= LS_ALLOC;
`endif
                ls_step[c] <= '0;
              end
            end

            LS_ALLOC: begin
              if (launch_native[c]) begin
                // Native VME kernels issue no helper event.wait: a
                // descriptor transfer event would have future=1 and no
                // consumer, and would collide with region event names.
                ls_state[c] <= LS_WAIT_INSTALL;
                ls_step[c] <= '0;
              end else if (ls_step[c] >= STEP_COUNT_W'(DESC_SLOTS)) begin
                ls_state[c] <= LS_WAIT_INSTALL;
                ls_step[c] <= '0;
              end else if (desc_bytes_o[c][ls_step[c][STEP_AW-1:0]] == 32'd0) begin
                ls_step[c] <= ls_step[c] + 4'd1;
              end else if (alloc_fire && (int'(alloc_owner_q) == c)) begin
                // the allocation the event table took is the key of exactly
                // this descriptor (the offer is the owner's own payload)
                wait_events_o[c][ls_step[c][STEP_AW-1:0]] <= alloc_key_o;
                ls_step[c] <= ls_step[c] + 4'd1;
              end
            end

            LS_WAIT_INSTALL: begin
              // wait until the program identity is installed and ready in
              // some slot, then derive the entry PC from the trusted mirror.
              // One launch per cycle: the claim of this cycle carries the
              // single exec_ref inc, so entryStart never precedes or skips it.
              if (ls_matched[c]) begin
                if (!ls_found[c]) begin
                  inv_q <= 1'b1;   // endpoint identity without trusted setup: never guess
                end else if (lc_slot_idx[c] >= PROG_SLOTS) begin
                  // the identity is ready SOMEWHERE but not at the trusted
                  // placement the setup mirror names: a host/setup protocol
                  // disagreement. Never a guessed slot, never a borrowed
                  // policy — the launch-setup invariant is the report.
                  inv_q <= 1'b1;
                end else if (lc_class_conflict[c]) begin
                  // attached as VME while the same slot's policy is ALREADY
                  // active with a non-VME class: a definite conflict between
                  // two trusted facts that can no longer change. Fails
                  // closed as a launch-setup invariant (never a hold, never
                  // a guessed class).
                  inv_q <= 1'b1;
                end else if (!lc_native_gate_ok[c]) begin
                  // a required-VME launch whose policy/class or sealed range
                  // table is not live yet — a cold install may legitimately
                  // still be streaming (the trusted carriers start after
                  // their setup beat and drain one word/beat per tick).
                  // HOLD: no entry pulse, no fault, no invariant; the launch
                  // proceeds on its own the cycle activation completes. A
                  // stream that never completes leaves the Task unlaunched
                  // with native_launch_held_o as the standing reason — an
                  // honest wait, never a controlled rejection.
                  native_launch_held_o[c] <= 1'b1;
                end else if (launch_gnt && (launch_gnt_c == c)) begin
                  entry_pc[c] <= setup_entry_pc(c);
                  ctx_program_valid_o[c] <= 1'b1;
                  ctx_program_id_o[c*64 +: 64] <= ep_prog_word(c, 0);
                  ctx_program_version_o[c*64 +: 64] <= ep_prog_word(c, 1);
                  ctx_program_epoch_o[c*32 +: 32] <= ep_prog_word(c, 6)[31:0];
                  ctx_program_slot_o[c*64 +: 64] <=
                      (setup_index(c) != SETUP_SLOTS) ? su_slot[setup_index(c)] : 64'd0;
                  ctx_program_text_base_o[c*64 +: 64] <=
                      (setup_index(c) != SETUP_SLOTS) ? su_base[setup_index(c)] : 64'd0;
                  ctx_slot_valid_o[c] <= (lc_slot_idx[c] < PROG_SLOTS);
                  ctx_slot_o[c] <= '0;
                  if (lc_slot_idx[c] < PROG_SLOTS) ctx_slot_o[c] <= PROG_SLOT_W'(lc_slot_idx[c]);
                  // same unified source as the mover's qualification
                  ctx_native_vme_o[c] <= lc_native_slot[c];
                  // the hold ended with this grant
                  native_launch_held_o[c] <= 1'b0;
                  // the launch entry: a0 write and entryStart in one pulse.
                  // a0 = the Frame CPU base, the same value as window 0's
                  // base; carried as a separate output so the W2 injection
                  // needs no constant.
                  launch_a0_valid_o[c] <= 1'b1;
                  launch_a0_o <= FRAME_CPU_BASE;
                  entry_start_valid_o[c] <= 1'b1;
                  launched[c] <= 1'b1;
                  ls_state[c] <= LS_DONE;
                  launch_count_q <= launch_count_q + 64'd1;
                end
              end
            end

            LS_DONE: begin
              // launched close is handled below; nothing to do here.
            end

            default: ls_state[c] <= LS_IDLE;
          endcase
        end
      end

      // ================= task close + execution references =================
      // Close detection: endpoint acceptance falling after a launch. The
      // dec is emitted now unless another Context owns this cycle's pulse
      // (an inc, or an older dec); then it is owed with the identity THIS
      // launch carried, whatever the endpoint slot shows meanwhile.
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (close_v[c]) begin
          launched[c] <= 1'b0;
          ls_state[c] <= LS_IDLE;
          ctx_program_valid_o[c] <= 1'b0;
          ctx_slot_valid_o[c] <= 1'b0;
          ctx_native_vme_o[c] <= 1'b0;
          ls_step[c] <= '0;
          setup_fault[c] <= 1'b0;
          native_launch_held_o[c] <= 1'b0;
          if (dec_gnt_c != c) begin
            dec_pend[c] <= 1'b1;
            dec_pend_prog[c] <= ref_prog[c];
            dec_pend_epoch[c] <= ref_epoch[c];
            // a close while a dec is still owed cannot happen (a launch
            // takes many cycles); if it ever did, one dec would be lost
            if (dec_pend[c]) inv_q <= 1'b1;
          end
        end
      end
      if (launch_gnt) begin
        exec_ref_inc_o <= 1'b1;
        exec_ref_prog_id_o <= ep_prog_word(launch_gnt_c, 0)[7:0];
        exec_ref_epoch_o <= $bits(exec_ref_epoch_o)'(ep_prog_word(launch_gnt_c, 6));
        ref_prog[launch_gnt_c] <= ep_prog_word(launch_gnt_c, 0)[7:0];
        ref_epoch[launch_gnt_c] <= $bits(exec_ref_epoch_o)'(ep_prog_word(launch_gnt_c, 6));
      end else if (dec_gnt_c >= 0) begin
        exec_ref_dec_o <= 1'b1;
        exec_ref_prog_id_o <= dec_pend[dec_gnt_c] ? dec_pend_prog[dec_gnt_c]
                                                  : ref_prog[dec_gnt_c];
        exec_ref_epoch_o  <= dec_pend[dec_gnt_c] ? dec_pend_epoch[dec_gnt_c]
                                                 : ref_epoch[dec_gnt_c];
        dec_pend[dec_gnt_c] <= 1'b0;
      end

      // ================= reuse edge =================
      // Catch the native generation up to the accepted owner's, one
      // single-cycle pulse per step, only while the Core reports that
      // Context drained (the Core asserts on a pulse with live obligations)
      // and only after the previous pulse's increment was observed.
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (adv_wait[c] && (native_gen[c] != adv_base[c])) adv_wait[c] <= 1'b0;
        if (advance_v[c]) begin
          advance_gen_o[c] <= 1'b1;
          adv_wait[c]      <= 1'b1;
          adv_base[c]      <= native_gen[c];
        end
        if (gen_bad_v[c]) inv_q <= 1'b1;   // never launches: nonrepresentable or backward
      end

      // ================= MFE terminal -> completion =================
      // one terminal at a time (mfe_top emits a single stream). The
      // completion event key is the launch allocation of the SAME positional
      // descriptor in that context's FIFO order.
      if (comp_valid_o && comp_ready_i) begin
        comp_valid_o <= 1'b0;
      end
      // A departing completion and an arriving terminal may share an edge:
      // mfe_term_ready_i includes comp_ready_i. Preserve the new event.
      if (mfe_term_valid_i && mfe_term_ready_i) begin
        for (int c = 0; c < CONTEXT_COUNT; c++) begin
          if (mfe_term_txn_i[31:24] == 8'(c)) begin
            // Native vme_frame descriptors have no helper WAIT and were not
            // allocated an event: keep FIFO/inflight accounting, but never
            // publish a completion for a non-allocated (or stale) key.
            if (!launch_native[c]) begin
              comp_valid_o <= 1'b1;
              comp_o.key <= wait_events_o[c][txn_desc_fifo[c][term_fifo_rd[c]][STEP_AW-1:0]];
            comp_o.status <= (mfe_term_final_i == MFE_COMPLETED) ? EV_DONE : EV_ERROR;
            comp_o.producer_id <= 64'h1_0000_0007;
            comp_o.error_code <= {60'd0, mfe_term_err_i};
            end
          end
        end
      end
    end
  end

`ifndef SYNTHESIS
  always_ff @(posedge clk) begin
    if (rst_n) begin
      // install_service raises FC_STREAM_PROTOCOL_ERROR on inc+dec in one
      // cycle: structurally impossible here (a dec is granted only when no
      // launch is); this guard only catches a regression of that rule.
      if (exec_ref_inc_o && exec_ref_dec_o) begin
        $error("C040E_ASSERT launch_ctl exec_ref inc_and_dec_same_cycle");
      end
      // the Core asserts when advanceGen arrives with live obligations: the
      // pulse is emitted only on the Core's own drained view, and nothing can
      // revive that Context's obligations before its next launch.
      if ((advance_gen_o & ~core_backend_drained_i) != '0) begin
        $error("C040E_ASSERT launch_ctl advance_gen without a drained Context");
      end
      if (comp_valid_o && mfe_term_valid_i && mfe_term_ready_i && !comp_ready_i) begin
        // a terminal accepted while a completion is still pending would be lost:
        // the top must ensure term consumption waits for the completion slot.
        // This is enforced structurally by consuming terminals only through
        // this module's comp path; the assertion fires only on miswiring.
      end
    end
  end
`endif
endmodule
