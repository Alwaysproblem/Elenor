// vme_launch_mover.sv — C048 native-frame launch-agent data movement.
//
// One pure sequencer in front of the existing C032 mfe_top for `vme_frame`
// Tasks. It owns NO data storage and never touches l1_bank: every byte move
// is an mfe_top descriptor, whose local leg is the existing C040d
// mfe_l1_port -> lsu_mslot second requester on the same physical l1_bank the
// scalar and vector LSU use.
//
// Inputs are the Tile CTRL endpoint's three accepted TASK_BIND_DESC records
// of the Task (two dir_in=1 inputs and one dir_in=0 output), plus the real
// ledger Frame placement/owner identity. The mover validates the set against
// the current reservation and publishes only real MFE settlements:
//
//   * capture only when launch_closed && setup_ready (launch_ctl finished
//     placement + binding install) && place_valid && ctx_accepted, with
//     launch_count == 3; a scalar 0..2 table is ignored;
//   * exactly two readable dir_in=1 inputs and one writable dir_in=0 output,
//     each extent inside the reserved Frame and inside its binding extent,
//     all MFE-width fields representable, and the three Frame extents
//     pairwise disjoint (scratch stays local; it is never an output move);
//   * submit both input descriptors; after BOTH real input terminals settle
//     MFE_COMPLETED, publish the reliable PHASE_SIGNAL INPUT_RELEASED;
//     inputs_ready_o is a LEVEL that rises only after that handshake, so the
//     Core can never run/finish before the Group has been told the inputs are
//     released; only then may the Task proceed to final_store_visible_i;
//   * wait for the Task-qualified final_store_visible_i, then submit the
//     output descriptor;
//   * output_ready_o is a one-cycle pulse on the real output COMPLETED
//     terminal; after it, publish the reliable PHASE_SIGNAL OUTPUT_READY on
//     the same phase channel, with phase_direction_o selecting the event;
//   * the two phases use separate handshakes and are ordered: OUTPUT_READY is
//     never presented before INPUT_RELEASED was accepted, and neither phase
//     is presented for a cancelled/faulted Task;
//   * cancellation marks every outstanding native txn at mfe_cancel_* and
//     stops new submits; cancelled_o is set only after every marked txn has
//     delivered its real terminal. No timeout, no synthetic terminal and no
//     phase is ever published for a cancelled or faulted Task.
//
// Terminal stream: Top broadcasts mfe_top's terminal to launch_ctl (the sole
// C033 completion consumer) and to this mover. mfe_term_ready_o is therefore
// always 1; the mover only acts on mfe_term_fire_i (the actual mfe_top
// handshake) and ignores txn ids it does not own.
//
// txn_id = {8'(ctx_slot), 24'(monotonic seq)}: the same context byte
// launch_ctl decodes on mfe_desc_fire_i/terminal, and descriptors are copied
// verbatim from the endpoint table so launch_ctl's per-descriptor bookkeeping
// matches.
`timescale 1ns/1ps

module vme_launch_mover
  import c029_params_pkg::*;
  import c032_mfe_pkg::*;
  import c040_endpoint_pkg::*;
  import c033_event_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = C2_CONTEXTS,
  // Native vme_frame set: two inputs + one output.
  parameter int unsigned DESC_COUNT = 3,
  // Same flat endpoint table shape launch_ctl consumes; only records 0..2
  // are used. The endpoint's own default DESC_SLOTS is SLOT_COUNT (16), so
  // three records are ordinary table entries, not a new wire capacity.
  parameter int unsigned EP_DESC_SLOTS = SLOT_COUNT
) (
  input  logic clk,
  input  logic rst_n,

  // ---- accepted TASK_BIND_DESC table / Task facts (Tile CTRL endpoint) ----
  input  logic [CONTEXT_COUNT-1:0] launch_closed_i,
  input  logic [CONTEXT_COUNT*64-1:0] launch_count_i,   // [c*64 +: 64]
  input  logic [CONTEXT_COUNT*EP_DESC_SLOTS*$bits(launch_desc_t)-1:0] launch_desc_flat_i,
  input  logic [CONTEXT_COUNT-1:0] ctx_accepted_i,
  input  logic [CONTEXT_COUNT-1:0] ctx_cancelled_i,
  // launch_ctl has installed the real Frame placement AND every descriptor
  // binding of this launch (LS_BIND done). Descriptor submit before this
  // fact would race the binder and is refused here.
  input  logic [CONTEXT_COUNT-1:0] setup_ready_i,
  input  logic [CONTEXT_COUNT-1:0] place_valid_i,
  input  logic [CONTEXT_COUNT*64-1:0] place_ctx_generation_i,   // [c*64 +: 64]
  input  logic [CONTEXT_COUNT*64-1:0] place_arena_generation_i, // [c*64 +: 64]
  input  logic [CONTEXT_COUNT*64-1:0] place_reserved_bytes_i,   // [c*64 +: 64]
   input  owner_t [CONTEXT_COUNT-1:0] ctx_owner_i,
  // Authenticated VME class of each Context's bound program identity
  // (launch_ctl's combinational resolve: trusted-setup mirror +
  // install_service ready + policy slot class). The mover engages ONLY a
  // Context of this class; a helper-class Task (scalar/RVV) moves its frame
  // set through its own kernel-issued MFE_SUBMIT/WAIT pairs, so its
  // TASK_BIND_DESC record count is never read as a class.
  input  logic [CONTEXT_COUNT-1:0] ctx_native_vme_i,

  // ---- mfe_top descriptor ingress (Top arbitrates with the scalar helper) ----
  output logic        mfe_desc_valid_o,
  input  logic        mfe_desc_ready_i,
  output mfe_desc_t   mfe_desc_o,

  // ---- mfe_top terminal broadcast (consumed by launch_ctl and this mover) ----
  input  logic        mfe_term_valid_i,
  input  logic        mfe_term_fire_i,   // real mfe_top term_valid && term_ready
  output logic        mfe_term_ready_o,  // always 1: never drops a broadcast
  input  mfe_terminal_t mfe_term_i,

  // ---- cancel marks for owned native txns (Top OR/muxes with scalar path) ----
  output logic        mfe_cancel_valid_o,
  output logic [31:0] mfe_cancel_txn_o,

  // ---- Core run gate / Task-qualified memory fact ----
  input  logic [CONTEXT_COUNT-1:0] final_store_visible_i,
  output logic [CONTEXT_COUNT-1:0] inputs_ready_o,   // both inputs + INPUT_RELEASED accepted
  output logic [CONTEXT_COUNT*2-1:0] input_done_o,   // [c*2 +: 2] one-cycle pulses
  output logic [CONTEXT_COUNT-1:0] output_ready_o,   // one-cycle pulse

  // ---- reliable PHASE_SIGNAL(OUTPUT_READY) request to the endpoint ----
  output logic [CONTEXT_COUNT-1:0] phase_valid_o,
  input  logic [CONTEXT_COUNT-1:0] phase_ready_i,
  output owner_t [CONTEXT_COUNT-1:0] phase_owner_o,
  output logic [CONTEXT_COUNT-1:0] phase_direction_o,

  // ---- accounting / observability ----
  output logic [CONTEXT_COUNT-1:0] busy_o,
  // Endpoint DRAIN must wait even between STOP and the first output descriptor.
  // WAIT_CLOSE only retains the old owner; it owes no transfer or phase.
  output logic [CONTEXT_COUNT-1:0] work_pending_o,
  output logic [CONTEXT_COUNT*3-1:0] outstanding_o,  // [c*3 +: 3] live descriptor count
  output logic [CONTEXT_COUNT-1:0] fault_o,
  output logic [CONTEXT_COUNT-1:0] cancelled_o,
  output logic [CONTEXT_COUNT*4-1:0] state_o          // [c*4 +: 4]
);

  localparam int unsigned DESC_W = $bits(launch_desc_t);
  localparam logic [3:0] S_IDLE = 4'd0, S_IN0 = 4'd1, S_IN1 = 4'd2,
    S_WAIT_IN = 4'd3, S_WAIT_STORE = 4'd4, S_OUT = 4'd5,
    S_WAIT_OUT = 4'd6, S_PHASE = 4'd7, S_DRAIN = 4'd8, S_WAIT_CLOSE = 4'd9,
    S_IN_PHASE = 4'd10;

  initial begin : shape_checks
    assert (CONTEXT_COUNT == C1_CONTEXTS || CONTEXT_COUNT == C2_CONTEXTS)
      else $fatal(1, "C048M_ASSERT unsupported Context count");
    assert (DESC_COUNT == 3)
      else $fatal(1, "C048M_ASSERT native frame set is two inputs + one output");
    assert (EP_DESC_SLOTS >= DESC_COUNT)
      else $fatal(1, "C048M_ASSERT endpoint table cannot hold three descriptors");
  end

  // ------------------------------------------------------------------
  // per-Context state (metadata only; no Frame bytes)
  // ------------------------------------------------------------------
  logic [3:0] state [CONTEXT_COUNT];
  launch_desc_t d_q [CONTEXT_COUNT][DESC_COUNT];  // canonical: 0,1 inputs; 2 output
  owner_t owner_q [CONTEXT_COUNT];
  logic [31:0] ctx_gen_q [CONTEXT_COUNT], arena_gen_q [CONTEXT_COUNT];

  logic [23:0] txn_seq [CONTEXT_COUNT];
  logic [31:0] txn_q [CONTEXT_COUNT][DESC_COUNT];
  logic [DESC_COUNT-1:0] live_q [CONTEXT_COUNT];
  logic [2:0] live_count [CONTEXT_COUNT];
  logic [DESC_COUNT-1:0] done_q [CONTEXT_COUNT];
  logic [DESC_COUNT-1:0] cancel_marked [CONTEXT_COUNT];
  logic [1:0] in_pulse [CONTEXT_COUNT];
  logic out_pulse [CONTEXT_COUNT];
  logic inputs_ready_q [CONTEXT_COUNT];      // both Frame input DMAs settled
  logic input_phase_done_q [CONTEXT_COUNT]; // INPUT_RELEASED handshake accepted
  logic phase_valid_q [CONTEXT_COUNT];
  logic phase_dir_q [CONTEXT_COUNT];
  logic cancel_q [CONTEXT_COUNT];
  logic fault_q [CONTEXT_COUNT];
  logic cancelled_q [CONTEXT_COUNT];

  // ------------------------------------------------------------------
  // pure helpers
  // ------------------------------------------------------------------
  function automatic launch_desc_t ep_desc(input int c, input int k);
    ep_desc = launch_desc_flat_i[(c*EP_DESC_SLOTS + k)*DESC_W +: DESC_W];
  endfunction

  function automatic logic fits32(input word_t v);
    fits32 = (v[63:32] == 32'd0);
  endfunction

  // bytes <= limit && off <= limit - bytes, never forming off+bytes.
  function automatic logic extent_fits(input word_t bytes, input word_t off,
                                       input word_t limit);
    extent_fits = 1'b0;
    if (bytes != 64'd0 && bytes <= limit)
      extent_fits = (off <= (limit - bytes));
  endfunction

  function automatic logic extent_overlap(input word_t a_off, input word_t a_bytes,
                                           input word_t b_off, input word_t b_bytes);
    extent_overlap = 1'b0;
    if (a_bytes != 64'd0 && b_bytes != 64'd0)
      extent_overlap = !((a_off + a_bytes <= b_off) || (b_off + b_bytes <= a_off));
  endfunction

  function automatic logic desc_ok(input launch_desc_t d, input logic dir_in,
                                   input word_t reserved);
    logic ok;
    ok = fits32(d.bytes) && fits32(d.frame_offset) && fits32(d.binding_offset) &&
         fits32(d.binding_bytes) && fits32(d.binding_id) &&
         fits32(d.binding_generation) && (d.bytes != 64'd0) &&
         (d.dir_in == dir_in) && (dir_in ? d.readable : d.writable) &&
         extent_fits(d.bytes, d.frame_offset, reserved) &&
         extent_fits(d.bytes, d.binding_offset, d.binding_bytes);
    desc_ok = ok;
  endfunction

  // canonical descriptor index of a submit state (-1 for no submit state)
  function automatic int desc_state_idx(input logic [3:0] s);
    int r;
    r = -1;
    if (s == S_IN0) r = 0;
    else if (s == S_IN1) r = 1;
    else if (s == S_OUT) r = 2;
    desc_state_idx = r;
  endfunction

  function automatic mfe_desc_t desc_make(input int c, input int k);
    mfe_desc_t d;
    d.txn_id = {8'(c), txn_seq[c]};
    d.src_kind = (k < 2) ? KIND_EXT : KIND_LOCAL;
    d.dst_kind = (k < 2) ? KIND_LOCAL : KIND_EXT;
    d.binding_id = d_q[c][k].binding_id[31:0];
    d.binding_generation = d_q[c][k].binding_generation[31:0];
    d.binding_offset = d_q[c][k].binding_offset[31:0];
    d.local_offset = d_q[c][k].frame_offset[31:0];
    d.bytes = d_q[c][k].bytes[31:0];
    d.ctx_slot = 32'(c);
    d.ctx_generation = ctx_gen_q[c];
    d.arena_generation = arena_gen_q[c];
    d.scope_epoch = 32'd0;
    desc_make = d;
  endfunction

  // ------------------------------------------------------------------
  // descriptor submit arbitration (lowest Context with a submit state)
  // ------------------------------------------------------------------
  logic [CONTEXT_COUNT-1:0] desc_want;
  int desc_ctx;
  int desc_k;
  mfe_desc_t desc_sel;
  logic [CONTEXT_COUNT-1:0] desc_fire_v;
  // A presented descriptor keeps its owner/index until the handshake. Without
  // this latch a second Context becoming ready while mfe_desc_ready_i is low
  // would swap the payload under a held valid.
  logic desc_held_q;
  int desc_owner_q;
  int desc_held_idx_q;
  int desc_owner_sel;
  int desc_idx_sel;

  always_comb begin
    desc_want = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      desc_want[c] = (desc_state_idx(state[c]) >= 0) && !cancel_q[c] &&
                     !fault_q[c] && !ctx_cancelled_i[c];
    end
    desc_ctx = -1;
    for (int c = CONTEXT_COUNT - 1; c >= 0; c--) begin
      if (desc_want[c]) desc_ctx = c;
    end
    desc_k = (desc_ctx >= 0) ? desc_state_idx(state[desc_ctx]) : 0;
    if (desc_held_q) begin
      desc_owner_sel = desc_owner_q;
      desc_idx_sel = desc_held_idx_q;
      mfe_desc_valid_o = !cancel_q[desc_owner_q] && !fault_q[desc_owner_q] &&
                         !ctx_cancelled_i[desc_owner_q];
      mfe_desc_o = desc_make(desc_owner_sel, desc_idx_sel);
    end else if (desc_ctx >= 0) begin
      desc_owner_sel = desc_ctx;
      desc_idx_sel = desc_k;
      mfe_desc_valid_o = 1'b1;
      mfe_desc_o = desc_make(desc_owner_sel, desc_idx_sel);
    end else begin
      desc_owner_sel = 0;
      desc_idx_sel = 0;
      mfe_desc_valid_o = 1'b0;
      mfe_desc_o = '0;
    end
    for (int c = 0; c < CONTEXT_COUNT; c++)
      desc_fire_v[c] = mfe_desc_valid_o && mfe_desc_ready_i && (desc_owner_sel == c);
  end

  // mfe_ready_o is a broadcast consumer: never backpressure a terminal.
  assign mfe_term_ready_o = 1'b1;

  // ------------------------------------------------------------------
  // terminal match (only a txn this mover owns)
  // ------------------------------------------------------------------
  logic term_hit;
  int term_c, term_k;
  always_comb begin
    term_hit = 1'b0;
    term_c = 0;
    term_k = 0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      for (int k = 0; k < DESC_COUNT; k++) begin
        if (!term_hit && live_q[c][k] && txn_q[c][k] == mfe_term_i.txn_id) begin
          term_hit = 1'b1;
          term_c = c;
          term_k = k;
        end
      end
    end
  end

  logic [CONTEXT_COUNT-1:0] term_dec_v;
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++)
      term_dec_v[c] = mfe_term_fire_i && term_hit && (term_c == c);
  end

  // ------------------------------------------------------------------
  // cancellation mark arbitration: one unmarked live txn per cycle
  // ------------------------------------------------------------------
  logic cancel_hit;
  int cancel_c, cancel_k;
  always_comb begin
    cancel_hit = 1'b0;
    cancel_c = 0;
    cancel_k = 0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      for (int k = 0; k < DESC_COUNT; k++) begin
        if (!cancel_hit && (state[c] == S_DRAIN) && live_q[c][k] &&
            !cancel_marked[c][k]) begin
          cancel_hit = 1'b1;
          cancel_c = c;
          cancel_k = k;
        end
      end
    end
  end
  assign mfe_cancel_valid_o = cancel_hit;
  assign mfe_cancel_txn_o = cancel_hit ? txn_q[cancel_c][cancel_k] : 32'd0;

  // ------------------------------------------------------------------
  // combinational outputs
  // ------------------------------------------------------------------
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      inputs_ready_o[c] = inputs_ready_q[c] && input_phase_done_q[c] &&
                          ctx_accepted_i[c] && !cancel_q[c] && !fault_q[c] &&
                          !ctx_cancelled_i[c];
      phase_valid_o[c] = phase_valid_q[c] && ctx_accepted_i[c] &&
                         !cancel_q[c] && !fault_q[c] && !ctx_cancelled_i[c];
      phase_owner_o[c] = owner_q[c];
      phase_direction_o[c] = phase_dir_q[c];
      busy_o[c] = (state[c] != S_IDLE);
      work_pending_o[c] = (state[c] != S_IDLE) && (state[c] != S_WAIT_CLOSE);
      outstanding_o[c*3 +: 3] = live_count[c];
      fault_o[c] = fault_q[c];
      cancelled_o[c] = cancelled_q[c];
      state_o[c*4 +: 4] = state[c];
      input_done_o[c*2 +: 2] = in_pulse[c];
      output_ready_o[c] = out_pulse[c];
    end
  end

  // ------------------------------------------------------------------
  // sequential
  // ------------------------------------------------------------------
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      desc_held_q <= 1'b0;
      desc_owner_q <= 0;
      desc_held_idx_q <= 0;
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        state[c] <= S_IDLE;
        owner_q[c] <= '0;
        ctx_gen_q[c] <= '0;
        arena_gen_q[c] <= '0;
        txn_seq[c] <= '0;
        live_q[c] <= '0;
        live_count[c] <= '0;
        done_q[c] <= '0;
        cancel_marked[c] <= '0;
        in_pulse[c] <= '0;
        out_pulse[c] <= '0;
        inputs_ready_q[c] <= 1'b0;
        input_phase_done_q[c] <= 1'b0;
        phase_valid_q[c] <= 1'b0;
        phase_dir_q[c] <= 1'b0;
        cancel_q[c] <= 1'b0;
        fault_q[c] <= 1'b0;
        cancelled_q[c] <= 1'b0;
        for (int k = 0; k < DESC_COUNT; k++) begin
          d_q[c][k] <= '0;
          txn_q[c][k] <= '0;
        end
      end
    end else begin
      // one-cycle pulses
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        in_pulse[c] <= '0;
        out_pulse[c] <= '0;
      end

      // ---- real terminal settlement (broadcast; owned txns only) ----
      if (mfe_term_fire_i && term_hit) begin : term_settle
        logic [DESC_COUNT-1:0] done_after;
        done_after = done_q[term_c];
        done_after[term_k] = 1'b1;
        live_q[term_c][term_k] <= 1'b0;
        if (mfe_term_i.final_state == MFE_COMPLETED) begin
          done_q[term_c][term_k] <= 1'b1;
          if (term_k < 2) begin
            in_pulse[term_c][term_k] <= 1'b1;
            if (done_after[1:0] == 2'b11 && !cancel_q[term_c] &&
                !fault_q[term_c] && !ctx_cancelled_i[term_c])
              inputs_ready_q[term_c] <= 1'b1;
          end else if (!cancel_q[term_c] && !fault_q[term_c] &&
                       !ctx_cancelled_i[term_c]) begin
            // The output phase is offered only when the FSM enters its
            // consumption state (S_PHASE); offering it while still in
            // S_WAIT_OUT would let a ready endpoint consume it twice.
            out_pulse[term_c] <= 1'b1;
          end
        end else if (mfe_term_i.final_state == MFE_FAULTED) begin
          fault_q[term_c] <= 1'b1;
          cancel_q[term_c] <= 1'b1;
          phase_valid_q[term_c] <= 1'b0;
        end else if (!cancel_q[term_c] && !fault_q[term_c]) begin
          // An ISOLATED terminal without a mover-issued cancel is a real
          // isolation fault, never a success.
          fault_q[term_c] <= 1'b1;
          cancel_q[term_c] <= 1'b1;
          phase_valid_q[term_c] <= 1'b0;
        end
      end

      // ---- one cancel mark per cycle for an unmarked live txn ----
      if (mfe_cancel_valid_o) cancel_marked[cancel_c][cancel_k] <= 1'b1;

      // ---- descriptor presenter hold ----
      if (mfe_desc_valid_o && mfe_desc_ready_i) begin
        desc_held_q <= 1'b0;
      end else if (mfe_desc_valid_o && !desc_held_q) begin
        desc_held_q <= 1'b1;
        desc_owner_q <= desc_owner_sel;
        desc_held_idx_q <= desc_idx_sel;
      end else if (desc_held_q) begin
        if (cancel_q[desc_owner_q] || fault_q[desc_owner_q] ||
            ctx_cancelled_i[desc_owner_q])
          desc_held_q <= 1'b0;
      end

      // ---- per-Context sequencing ----
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        // live count: a descriptor may be accepted in the same cycle an
        // older terminal settles; both effects are one assignment.
        live_count[c] <= live_count[c] +
                         (desc_fire_v[c] ? 3'd1 : 3'd0) -
                         (term_dec_v[c] ? 3'd1 : 3'd0);

        if (state[c] == S_IDLE) begin
          if (ctx_native_vme_i[c] && setup_ready_i[c] && place_valid_i[c] &&
              launch_closed_i[c] && ctx_accepted_i[c] && !ctx_cancelled_i[c] &&
              (launch_count_i[c*64 +: 64] == 64'd3)) begin : capture
            launch_desc_t rec[3];
            logic [63:0] reserved;
            int in_count, in0, in1, out_idx;
            logic ok;
            rec[0] = ep_desc(c, 0);
            rec[1] = ep_desc(c, 1);
            rec[2] = ep_desc(c, 2);
            reserved = place_reserved_bytes_i[c*64 +: 64];
            in_count = 0; in0 = -1; in1 = -1; out_idx = -1;
            for (int k = 0; k < 3; k++) begin
              if (rec[k].dir_in) begin
                if (in_count == 0) in0 = k; else in1 = k;
                in_count = in_count + 1;
              end else begin
                if (out_idx >= 0) out_idx = -2;  // more than one output
                else out_idx = k;
              end
            end
            ok = (in_count == 2) && (in0 >= 0) && (in1 >= 0) && (out_idx >= 0) &&
                 fits32(reserved) &&
                 // launch_ctl is the sole binder and names the owner generation
                 // as the Core's 16-bit Context generation zero-extended; the
                 // real Frame placement must carry exactly that owner.
                 (place_ctx_generation_i[c*64 +: 64] ==
                  {48'd0, ctx_owner_i[c].ctx.ctx_generation[15:0]}) &&
                 (place_arena_generation_i[c*64 +: 64][63:32] == 32'd0);
            if (ok)
              ok = desc_ok(rec[in0], 1'b1, reserved) &&
                   desc_ok(rec[in1], 1'b1, reserved) &&
                   desc_ok(rec[out_idx], 1'b0, reserved) &&
                   !extent_overlap(rec[in0].frame_offset, rec[in0].bytes,
                                   rec[in1].frame_offset, rec[in1].bytes) &&
                   !extent_overlap(rec[in0].frame_offset, rec[in0].bytes,
                                   rec[out_idx].frame_offset, rec[out_idx].bytes) &&
                   !extent_overlap(rec[in1].frame_offset, rec[in1].bytes,
                                   rec[out_idx].frame_offset, rec[out_idx].bytes);
            if (ok) begin
              d_q[c][0] <= rec[in0];
              d_q[c][1] <= rec[in1];
              d_q[c][2] <= rec[out_idx];
              owner_q[c] <= ctx_owner_i[c];
              ctx_gen_q[c] <= {16'd0, ctx_owner_i[c].ctx.ctx_generation[15:0]};
              arena_gen_q[c] <= place_arena_generation_i[c*64 +: 64][31:0];
              live_q[c] <= '0;
              live_count[c] <= '0;
              done_q[c] <= '0;
              cancel_marked[c] <= '0;
              in_pulse[c] <= '0;
              out_pulse[c] <= '0;
              inputs_ready_q[c] <= 1'b0;
              input_phase_done_q[c] <= 1'b0;
              phase_valid_q[c] <= 1'b0;
              phase_dir_q[c] <= 1'b0;
              cancel_q[c] <= 1'b0;
              fault_q[c] <= 1'b0;
              cancelled_q[c] <= 1'b0;
              state[c] <= S_IN0;
            end else begin
              // A 3-record table that is not the native frame set is refused
              // whole: zero descriptors submitted, no core open, no phase.
              fault_q[c] <= 1'b1;
              state[c] <= S_WAIT_CLOSE;
            end
          end
        end else if (state[c] == S_WAIT_CLOSE) begin
          if (!ctx_accepted_i[c] && live_count[c] == '0) begin
            // re-arm for the next launch; txn_seq stays monotonic
            state[c] <= S_IDLE;
            d_q[c][0] <= '0; d_q[c][1] <= '0; d_q[c][2] <= '0;
            owner_q[c] <= '0;
            ctx_gen_q[c] <= '0;
            arena_gen_q[c] <= '0;
            live_q[c] <= '0;
            live_count[c] <= '0;
            done_q[c] <= '0;
            cancel_marked[c] <= '0;
            in_pulse[c] <= '0;
            out_pulse[c] <= '0;
            inputs_ready_q[c] <= 1'b0;
            input_phase_done_q[c] <= 1'b0;
            phase_valid_q[c] <= 1'b0;
            phase_dir_q[c] <= 1'b0;
            cancel_q[c] <= 1'b0;
            fault_q[c] <= 1'b0;
            cancelled_q[c] <= 1'b0;
          end
        end else begin
          // active Task
          if (!cancel_q[c] && (ctx_cancelled_i[c] || !ctx_accepted_i[c])) begin
            // cancellation or an unexpected Task close: stop success paths,
            // mark every outstanding txn, and wait for real terminals.
            cancel_q[c] <= 1'b1;
            phase_valid_q[c] <= 1'b0;
        phase_dir_q[c] <= 1'b0;
            if (live_count[c] + (desc_fire_v[c] ? 3'd1 : 3'd0) -
                (term_dec_v[c] ? 3'd1 : 3'd0) == '0) begin
              if (!fault_q[c]) cancelled_q[c] <= 1'b1;
              state[c] <= S_WAIT_CLOSE;
            end else begin
              state[c] <= S_DRAIN;
            end
          end else if (cancel_q[c] && (state[c] != S_DRAIN) &&
                       (state[c] != S_WAIT_CLOSE)) begin
            if (live_count[c] == '0) begin
              if (!fault_q[c]) cancelled_q[c] <= 1'b1;
              state[c] <= S_WAIT_CLOSE;
            end else begin
              state[c] <= S_DRAIN;
            end
          end else begin
            case (state[c])
              S_IN0: begin
                if (desc_fire_v[c]) begin
                  txn_q[c][0] <= {8'(c), txn_seq[c]};
                  txn_seq[c] <= txn_seq[c] + 24'd1;
                  live_q[c][0] <= 1'b1;
                  state[c] <= S_IN1;
                end
              end
              S_IN1: begin
                if (desc_fire_v[c]) begin
                  txn_q[c][1] <= {8'(c), txn_seq[c]};
                  txn_seq[c] <= txn_seq[c] + 24'd1;
                  live_q[c][1] <= 1'b1;
                  state[c] <= S_WAIT_IN;
                end
              end
              S_WAIT_IN: begin
                if (done_q[c][0] && done_q[c][1] && !fault_q[c]) begin
                  // INPUT_RELEASED is the first reliable phase; the Task does
                  // not proceed to the output store/transfer until it fires.
                  phase_valid_q[c] <= 1'b1;
                  phase_dir_q[c] <= PHASE_INPUT_RELEASED;
                  state[c] <= S_IN_PHASE;
                end
              end
              S_IN_PHASE: begin
                if (phase_valid_o[c] && phase_ready_i[c]) begin
                  phase_valid_q[c] <= 1'b0;
                  input_phase_done_q[c] <= 1'b1;
                  state[c] <= S_WAIT_STORE;
                end
              end
              S_WAIT_STORE: begin
                if (final_store_visible_i[c] && !fault_q[c])
                  state[c] <= S_OUT;
              end
              S_OUT: begin
                if (desc_fire_v[c]) begin
                  txn_q[c][2] <= {8'(c), txn_seq[c]};
                  txn_seq[c] <= txn_seq[c] + 24'd1;
                  live_q[c][2] <= 1'b1;
                  state[c] <= S_WAIT_OUT;
                end
              end
              S_WAIT_OUT: begin
                if (done_q[c][2] && !fault_q[c]) begin
                  phase_valid_q[c] <= 1'b1;
                  phase_dir_q[c] <= PHASE_OUTPUT_READY;
                  state[c] <= S_PHASE;
                end
              end
              S_PHASE: begin
                if (phase_valid_o[c] && phase_ready_i[c]) begin
                  phase_valid_q[c] <= 1'b0;
                  phase_dir_q[c] <= 1'b0;
                  state[c] <= S_WAIT_CLOSE;
                end
              end
              S_DRAIN: begin
                if (live_count[c] == '0) begin
                  if (fault_q[c]) begin
                    state[c] <= S_WAIT_CLOSE;
                  end else begin
                    cancelled_q[c] <= 1'b1;
                    state[c] <= S_WAIT_CLOSE;
                  end
                end
              end
              default: state[c] <= S_WAIT_CLOSE;
            endcase
          end
        end
      end
    end
  end

`ifndef SYNTHESIS
  always_ff @(posedge clk) begin
    if (rst_n) begin
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (live_count[c] > 3'(DESC_COUNT))
          $error("C048M_ASSERT live descriptor count out of range");
        if (mfe_term_fire_i && term_hit && (term_c == c) && !live_q[c][term_k])
          $error("C048M_ASSERT terminal for a non-live descriptor");
        if (phase_valid_q[c] && state[c] != S_IN_PHASE && state[c] != S_PHASE)
          $error("C048M_ASSERT phase offered outside its consumption state");
      end
      if (mfe_term_fire_i && !mfe_term_valid_i)
        $error("C048M_ASSERT term_fire without term_valid");
    end
  end
`endif
endmodule
