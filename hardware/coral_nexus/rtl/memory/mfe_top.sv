// mfe_top.sv — C032 MFE direct-move engine with per-transaction settlement.
//
// Direct moves only: one accepted descriptor is exactly one transaction; a
// bounded in-flight set of records (INFLIGHT, default 4) each run the FSM
// PARSE -> AUTHORIZE -> SEGMENT -> <segment legs> -> TERMINAL -> DONE and
// split the move into LINE_BYTES segments on two legs:
//   * the C023-style external channel (pipeline_validator/cosim/wire.py
//     MEM_REQ / MEM_RSP / TERMINAL_ACK, served by memory_service.py);
//   * the C040d shared-L1 local leg (mfe_local_req_t / mfe_local_rsp_t to
//     rtl/memory/mfe_l1_port.sv, the adapter onto the SAME real l1_bank
//     bytes the scalar LSU uses).
// Indexed/gather/scatter and per-page leases stay C055-C057; no empty module
// is created for them here.
//
// The engine owns NO local memory and no copy bridge. A record holds exactly
// one bounded LINE_BYTES transfer register for the segment in flight, and it
// is loaded only with real bytes: an external MEM_RSP payload on its way in,
// a real local read response on its way out. Nothing else is staged and the
// write path never fabricates bytes.
//
// Descriptor sides: one leg is the Frame-local arena (KIND_LOCAL +
// local_offset, resolved to bank bytes by the installed shared-L1
// placement), the other is an external L2-view/HBM binding carried as
// (binding_id, binding_generation, binding_offset). Any other kind
// combination is a PARSE fault.
//
// Segment legs (both directions run each external request and each local
// request of a segment under the same wire-segment transaction id):
//   * inbound  (KIND_EXT -> KIND_LOCAL): external read request -> external
//     response -> transfer register -> ONE real local write, accepted,
//     completed and released by the shared bank -> external TERMINAL_ACK.
//     The wire obligation is never acknowledged before the local write
//     completed, so an acknowledged byte is a byte visible in the L1.
//   * outbound (KIND_LOCAL -> KIND_EXT): ONE real local read -> transfer
//     register -> external write request carrying exactly the bytes the bank
//     returned -> external response -> external TERMINAL_ACK. No external
//     write is presented before its local read completed.
// A local response with a nonzero status is a fault that carries no valid
// bytes (c031_lsu_pkg SPM_STS_* by value: ERR_RANGE, ERR_BINDING for a stale
// or missing Frame placement, ERR_MEMORY, ERR_UNINITIALIZED for never-written
// local bytes); it is never turned into data.
//
// Local port discipline: at most one accepted local request is outstanding
// across the port. A presented request is parked and keeps its fields until
// the handshake; a cancel retraction is the only withdrawal and it drops
// valid before any handshake can fire. A response is applied only to the
// record that owns the outstanding request with the same id; anything else
// (duplicate, never issued, already consumed) is consumed as stale and never
// applied. The adapter presents a response only after the bank released the
// request, so a completed local write in this engine means genuinely shared,
// visible L1 bytes with no bank reference left open.
//
// AUTHORIZE performs the per-field C013-style checks against the installed
// binding table (the live entry of the descriptor's OWN owner and
// id+generation, direction permission, offset+bytes range with wrap-free
// arithmetic, Frame-local range inside LOCAL_BYTES, non-zero length). A
// violation settles FAULTED with the matching error code, moves zero bytes
// and issues zero external and zero local requests. A descriptor whose
// Context/arena generation is not the one its entry was installed under has
// no live entry and faults here (ERR_BINDING); the installed placement is
// still checked on the local leg, so a placement that moved after the
// authorization faults on the first local leg of the segment.
//
// Cancel semantics (all marks settle through transfer_cancel_tracker):
//   * cancel only marks CANCEL_REQUESTED; it never settles anything;
//   * a mark observed before the current step's request is accepted stops
//     issuing: no external write leg and no local leg is accepted after the
//     mark and the transaction settles ISOLATED (an in-flight external read
//     response is absorbed, not delivered, whether it is still on the wire or
//     already parked in the transfer register);
//   * a request already accepted before the mark always runs to its real
//     completion, external or local: a cancelled transaction still owning an
//     accepted write leg waits for that write's real ACK and settles
//     COMPLETED (the effect happened) — never a timeout shortcut, a dropped
//     owner or an overwritten buffered reply;
//   * same-edge cancel+completion yields exactly one terminal (the settle wins;
//     the late mark is counted stale by the tracker).
//
// Wire obligations: every accepted MEM_REQ gets exactly one TERMINAL_ACK
// (COMPLETED delivered / ISOLATED absorbed / FAULTED transport or local-leg
// fault) before the transaction settles, and every accepted local request
// gets exactly one consumed response before its record settles; the ledgers
// must close to zero.
//
// Poison: isolation_failed_i, or any refused tracker command, sets a sticky
// poison that refuses new descriptor starts until quiescent_reset_i arrives
// with every record free and no pending terminal. Poison is Group-owned state;
// a cancel or a new start never clears it. A quiescent_reset while not
// quiescent is refused (ERR_RESET) without clearing anything.
//
// Binding table (C041: owner-keyed, released per Task). An entry is
// (id, generation) under the EXACT owner triple (ctx_slot, ctx_generation,
// arena_generation) with its size and direction permissions, installed by
// the launch of the Task that owns it:
//   * access: AUTHORIZE accepts a descriptor only at the live entry whose
//     owner triple equals the descriptor's own provenance. One Task never
//     uses another Task's or another generation's entry or permissions, and
//     two Contexts may each hold their own entry for one shared read-only
//     view (independent permissions, independent release);
//   * install: an EXACT re-presentation (every field equal to a live entry)
//     is accepted as idempotent and changes nothing. The owner's live (id,
//     generation) presented with another size or other permissions (wider
//     OR narrower), and a replay of another Context generation of the same
//     Context slot for a live (id, generation), are conflicts: bind_ready_o
//     stays low and bind_conflict_o is high (fail closed; never merged,
//     never widened). Anything else takes a free entry, or keeps
//     bind_ready_o low while the table is full;
//   * release: ONLY the endpoint's matched local RETIRE of exactly that
//     owner (rel_valid_i, one cycle; by construction after that Task's
//     drain) clears its entries, all of them at the next clock edge. A
//     release naming no live entry changes nothing. A release whose owner
//     still has a live record (a retire the drain did not precede) is
//     refused whole and counted: no entry of that owner changes, so no
//     retire can cut an in-flight transaction short or turn its
//     authorization into a fault. A new install never evicts and nothing
//     but rst_n otherwise clears the table, so a Context slot relaunches
//     without any reset once its previous Task retired.
//
// The error-code space is shared with transfer_cancel_tracker.sv by value; see
// CODE_* localparams there. Wire field widths are transport containers, not
// frozen silicon widths.
`timescale 1ns/1ps

module mfe_top
  import c029_params_pkg::*;
  import c032_mfe_pkg::*;
#(
  parameter int unsigned INFLIGHT = MFE_INFLIGHT,  // bounded in-flight set; >= 2
  parameter int unsigned LOCAL_BYTES = 1024,       // Frame-local arena bytes a descriptor may name
  parameter int unsigned BINDINGS = 4              // installed binding table entries
) (
  input  logic clk,
  input  logic rst_n,

  // direct-move descriptor ingress (one transaction per accepted descriptor)
  input  logic        desc_valid_i,
  output logic        desc_ready_o,
  input  mfe_desc_t   desc_i,

  // binding table install (Frame/descriptor owner; trusted metadata)
  input  logic        bind_valid_i,
  output logic        bind_ready_o,
  input  mfe_binding_t bind_i,

  // per-Task binding release: the endpoint's matched, already-drained local
  // RETIRE of exactly this owner (one cycle, consumed when offered)
  input  logic                rel_valid_i,
  input  mfe_binding_owner_t rel_i,

  // cancel request mark: CANCEL_REQUESTED only, never settles
  input  logic        cancel_valid_i,
  input  logic [31:0] cancel_txn_i,

  // Group-owned poison control
  input  logic        isolation_failed_i,
  input  logic        quiescent_reset_i,
  output logic        poisoned_o,

  // local per-transaction terminal (exactly one per accepted descriptor)
  output logic          term_valid_o,
  input  logic          term_ready_i,
  output mfe_terminal_t term_o,

  // C023-style external channel
  output logic         mem_req_valid_o,
  input  logic         mem_req_ready_i,
  output mfe_mem_req_t mem_req_o,
  input  logic         mem_rsp_valid_i,
  output logic         mem_rsp_ready_o,
  input  mfe_mem_rsp_t mem_rsp_i,
  output logic         term_ack_valid_o,
  input  logic         term_ack_ready_i,
  output mfe_term_ack_t term_ack_o,

  // C040d shared-L1 local leg: at most one accepted request outstanding
  output logic           local_req_valid_o,
  input  logic           local_req_ready_i,
  output mfe_local_req_t local_req_o,
  input  logic           local_rsp_valid_i,
  output logic           local_rsp_ready_o,
  input  mfe_local_rsp_t local_rsp_i,

  output logic [$clog2(INFLIGHT+1)-1:0] outstanding_o,
  output logic [63:0] sent_o, rsps_o, acks_o, absorbed_o, stale_rsp_o,
  // local legs: accepted requests, consumed responses, consumed stale
  // responses, completed faults, legs withdrawn by a cancel before acceptance
  output logic [63:0] local_sent_o, local_rsps_o, local_stale_o, local_fault_o,
  output logic [63:0] local_retracted_o,
  output logic [63:0] tracker_terminals_o, tracker_stale_cancel_o, tracker_refused_o,
  output logic [3:0]  err_code_o,
  output logic        invariant_error_o,
  // binding table: live entries; the install presented this cycle conflicts
  // with a live owner entry; entries released by a matched local retire;
  // matched retires refused because the owner still had a live record
  output logic [BINDINGS-1:0] bind_live_o,
  output logic        bind_conflict_o,
  output logic [63:0] bind_released_o, bind_release_refused_o
);
  localparam int unsigned SW = (INFLIGHT <= 1) ? 1 : $clog2(INFLIGHT);
  localparam int unsigned BW = (BINDINGS <= 1) ? 1 : $clog2(BINDINGS);

  localparam logic [3:0] S_FREE = 4'd0, S_PARSE = 4'd1, S_AUTHORIZE = 4'd2, S_SEGMENT = 4'd3,
                         S_MOVE = 4'd4, S_WAIT = 4'd5, S_TERM = 4'd6, S_DONE = 4'd7,
                         S_LREQ = 4'd8, S_LWAIT = 4'd9;
  localparam logic GO_SEG = 1'b0, GO_DONE = 1'b1;

  // ---- per-record state ----
  logic [3:0] rstate [INFLIGHT];
  logic [1:0] r_src_kind [INFLIGHT], r_dst_kind [INFLIGHT];
  logic r_dir_in [INFLIGHT];
  logic [31:0] r_bid [INFLIGHT], r_bgen [INFLIGHT], r_boff [INFLIGHT], r_bytes [INFLIGHT];
  logic [31:0] r_local [INFLIGHT], r_moved [INFLIGHT], r_seglen [INFLIGHT], r_wtxn [INFLIGHT];
  logic [31:0] r_ctx [INFLIGHT], r_cgen [INFLIGHT], r_arena [INFLIGHT], r_scope [INFLIGHT];
  // One bounded transfer register per record: the segment's real bytes while
  // that segment is in flight (the only data the engine ever stages).
  logic [LINE_BYTES*8-1:0] r_stage [INFLIGHT];
  logic [1:0] r_final [INFLIGHT], r_wirefinal [INFLIGHT];
  logic [3:0] r_err [INFLIGHT];
  logic r_after [INFLIGHT], r_settled_cmd [INFLIGHT];
  logic [31:0] next_wtxn;
  logic [63:0] sent, rsps, acks, absorbed, stale_rsp;
  logic [63:0] local_sent, local_rsps, local_stale, local_fault, local_retracted;

  // ---- binding table: one owner-keyed entry per (owner, id, generation) ----
  logic [BINDINGS-1:0] bind_live_gated;
  logic [31:0] bind_id [BINDINGS], bind_gen [BINDINGS];
  mfe_extent_t bind_size [BINDINGS];
  logic [31:0] bind_ctx [BINDINGS], bind_cgen [BINDINGS], bind_arena [BINDINGS];
  logic bind_r [BINDINGS], bind_w [BINDINGS];
  logic [63:0] bind_released, bind_refused;

  // ---- tracker wiring ----
  logic tk_alloc_ready;
  logic [SW-1:0] tk_alloc_slot;
  logic [INFLIGHT-1:0] tk_free, tk_marked, tk_live, tk_settled, tk_acks_open;
  logic tk_term_valid;
  logic [31:0] tk_term_txn;
  logic [1:0] tk_term_final;
  logic [3:0] tk_term_err;
  logic settle_valid, release_valid;
  logic [SW-1:0] settle_slot, release_slot;

  // ---- selectors ----
  logic desc_have;
  logic [SW-1:0] desc_pick;
  logic bind_free_have, bind_same, bind_conflict;
  logic [BW-1:0] bind_pick;
  // per-Task release: entries of the retiring owner that clear at this edge
  logic [BINDINGS-1:0] rel_clear;
  logic rel_hit, rel_refused;
  int rel_clear_n;
  logic seg_grant_have;
  logic [SW-1:0] seg_grant;
  logic req_have, term_have, rsp_match;
  logic [SW-1:0] req_pick, term_pick, rsp_idx;
  logic lreq_have, lreq_busy, lreq_parked;
  logic [SW-1:0] lreq_pick, lreq_parked_idx;
  logic local_rsp_match;
  logic [SW-1:0] local_rsp_idx;
  logic mem_fire, rsp_fire, term_ack_fire, local_req_fire, local_rsp_fire;
  logic term_parked;
  logic [SW-1:0] term_parked_idx;
  logic [INFLIGHT-1:0] engine_free_mask;
  logic [LINE_BYTES*8-1:0] req_payload, lreq_data;
  // Events that several records can produce on one edge (a cancelled
  // external response and a retracted local leg belong to different
  // records): counted per record, so no increment is ever lost.
  logic [INFLIGHT-1:0] absorb_evt, retract_evt;
  int absorb_n, retract_n;
  int lwait_n;

  assign mem_fire = mem_req_valid_o && mem_req_ready_i;
  assign rsp_fire = mem_rsp_valid_i && mem_rsp_ready_o;
  assign term_ack_fire = term_ack_valid_o && term_ack_ready_i;
  assign local_req_fire = local_req_valid_o && local_req_ready_i;
  assign local_rsp_fire = local_rsp_valid_i && local_rsp_ready_o;

  // Bounded transfer register load: exactly the segment's bytes, zero padded
  // beyond the segment length (those bytes are never addressable).
  function automatic logic [LINE_BYTES*8-1:0] seg_data(
      input logic [LINE_BYTES*8-1:0] data, input logic [31:0] len);
    logic [LINE_BYTES*8-1:0] masked;
    masked = '0;
    for (int unsigned b = 0; b < LINE_BYTES; b++)
      if (b < len) masked[b*8 +: 8] = data[b*8 +: 8];
    return masked;
  endfunction

  always_comb begin
    desc_have = 1'b0; desc_pick = '0;
    for (int i = 0; i < INFLIGHT; i++)
      if (rstate[i] == S_FREE && !desc_have) begin
        desc_have = 1'b1; desc_pick = SW'(i);
      end
    engine_free_mask = '0;
    for (int i = 0; i < INFLIGHT; i++)
      if (rstate[i] == S_FREE) engine_free_mask[i] = 1'b1;
  end

  // Install decision against the live owner-keyed table (see the header): an
  // exact re-presentation is idempotent, a conflicting or stale replay of a
  // live owner entry is refused, anything else takes a free entry.
  always_comb begin
    bind_free_have = 1'b0; bind_pick = '0; bind_same = 1'b0; bind_conflict = 1'b0;
    for (int j = 0; j < BINDINGS; j++) begin
      if (!bind_live_gated[j] && !bind_free_have) begin
        bind_free_have = 1'b1; bind_pick = BW'(j);
      end
      if (bind_live_gated[j] && bind_id[j] == bind_i.id && bind_gen[j] == bind_i.generation &&
          bind_ctx[j] == bind_i.ctx_slot) begin
        if (bind_cgen[j] == bind_i.ctx_generation && bind_arena[j] == bind_i.arena_generation) begin
          if (bind_size[j] == bind_i.size && bind_r[j] == bind_i.readable &&
              bind_w[j] == bind_i.writable) bind_same = 1'b1;
          else bind_conflict = 1'b1;
        end else begin
          // another Context generation of this slot: a dead Task's replay
          bind_conflict = 1'b1;
        end
      end
    end
  end
  assign bind_ready_o = rst_n && (bind_same || (bind_free_have && !bind_conflict));
  assign bind_conflict_o = bind_valid_i && bind_conflict;
  assign bind_live_o = bind_live_gated;

  // The wire transaction id is allocated when a record leaves S_SEGMENT; the
  // request presenters pick the OLDEST allocated id, so a request held without
  // acceptance keeps its fields until the handshake (a cancel retraction is
  // the only withdrawal, and it drops valid rather than swapping payload).
  always_comb begin
    seg_grant_have = 1'b0; seg_grant = '0;
    for (int i = 0; i < INFLIGHT; i++)
      if (rstate[i] == S_SEGMENT && !tk_marked[i] && !seg_grant_have) begin
        seg_grant_have = 1'b1; seg_grant = SW'(i);
      end
  end

  always_comb begin
    req_have = 1'b0; req_pick = '0;
    for (int i = 0; i < INFLIGHT; i++)
      if (rstate[i] == S_MOVE && !tk_marked[i] && (!req_have || r_wtxn[i] < r_wtxn[req_pick])) begin
        req_have = 1'b1; req_pick = SW'(i);
      end
  end

  // The local request presenter. A record in S_LREQ is offered only while no
  // record owns an accepted local request (the single S_LWAIT record), so at
  // most one request is outstanding across the port; the oldest wire id goes
  // first. Like the wire TERMINAL_ACK presenter it parks its selection while
  // offered under local_req_ready_i=0, so the request stays stable until its
  // handshake and the park can only point at a record that is still in
  // S_LREQ (its own fire or a cancel retraction are the only ways out).
  always_comb begin
    lreq_busy = 1'b0;
    for (int i = 0; i < INFLIGHT; i++)
      if (rstate[i] == S_LWAIT) lreq_busy = 1'b1;
    lreq_have = 1'b0; lreq_pick = '0;
    if (lreq_parked && rstate[lreq_parked_idx] == S_LREQ) begin
      lreq_have = 1'b1; lreq_pick = lreq_parked_idx;
    end else begin
      for (int i = 0; i < INFLIGHT; i++)
        if (rstate[i] == S_LREQ && (!lreq_have || r_wtxn[i] < r_wtxn[lreq_pick])) begin
          lreq_have = 1'b1; lreq_pick = SW'(i);
        end
    end
  end

  // A cancelled record must never have a write accepted after the mark: on
  // both channels marked records are excluded from the presenter and
  // retracted before any handshake can fire.
  assign mem_req_valid_o = req_have;
  assign local_req_valid_o = lreq_have && !lreq_busy && !tk_marked[lreq_pick];

  always_comb begin
    // An external read carries no payload; an external write carries exactly
    // the bytes of the record's completed local read.
    req_payload = r_dir_in[req_pick] ? '0 : r_stage[req_pick];
    // A local read carries no payload; a local write carries exactly the
    // bytes of the record's received external response.
    lreq_data = r_dir_in[lreq_pick] ? r_stage[lreq_pick] : '0;
  end
  assign mem_req_o = '{txn_id: r_wtxn[req_pick], slice_id: 32'd0, slice_count: 32'd1,
    binding_id: r_bid[req_pick], binding_generation: r_bgen[req_pick],
    binding_offset: r_boff[req_pick] + r_moved[req_pick], length: r_seglen[req_pick],
    ctx_slot: r_ctx[req_pick], ctx_generation: r_cgen[req_pick],
    arena_generation: r_arena[req_pick], scope_epoch: r_scope[req_pick],
    write: !r_dir_in[req_pick], payload: req_payload};
  assign local_req_o = '{txn_id: r_wtxn[lreq_pick], ctx_slot: r_ctx[lreq_pick],
    ctx_generation: r_cgen[lreq_pick], arena_generation: r_arena[lreq_pick],
    local_offset: r_local[lreq_pick] + r_moved[lreq_pick], length: r_seglen[lreq_pick],
    write: r_dir_in[lreq_pick], data: lreq_data};

  // The wire TERMINAL_ACK presenter parks its selection. The min-id rescan
  // below runs every cycle, and a reordered MEM_RSP can move an OLDER wire id
  // into S_TERM while a younger one is already offered under
  // term_ack_ready_i=0; without the park the offered payload would be
  // swapped before its handshake. While parked, the parked record is the
  // only selection: its own fire is the only event that can take a record
  // out of S_TERM, so the park can never point at an overwritten or
  // re-allocated slot (r_wtxn/r_wirefinal are held constant in S_TERM).
  always_comb begin
    term_have = 1'b0; term_pick = '0;
    if (term_parked && rstate[term_parked_idx] == S_TERM) begin
      term_have = 1'b1; term_pick = term_parked_idx;
    end else begin
      for (int i = 0; i < INFLIGHT; i++)
        if (rstate[i] == S_TERM && (!term_have || r_wtxn[i] < r_wtxn[term_pick])) begin
          term_have = 1'b1; term_pick = SW'(i);
        end
    end
  end

  assign term_ack_valid_o = term_have;
  assign term_ack_o = '{txn_id: r_wtxn[term_pick], slice_id: 32'd0, slice_count: 32'd1,
                        final_state: r_wirefinal[term_pick]};

  // MEM_RSP matches on (txn_id, slice 0, binding_generation); anything else is
  // a stale response and is counted, never acknowledged.
  always_comb begin
    rsp_match = 1'b0; rsp_idx = '0;
    for (int i = 0; i < INFLIGHT; i++)
      if (rstate[i] == S_WAIT && r_wtxn[i] == mem_rsp_i.txn_id && mem_rsp_i.slice_id == 32'd0 &&
          r_bgen[i] == mem_rsp_i.binding_generation && !rsp_match) begin
        rsp_match = 1'b1; rsp_idx = SW'(i);
      end
  end
  assign mem_rsp_ready_o = rst_n;

  // A local response matches only the record that owns the accepted local
  // request carrying the same wire-segment id; anything else is a stale
  // response (duplicate, never issued, already consumed): counted, consumed
  // to keep the channel alive, never applied.
  always_comb begin
    local_rsp_match = 1'b0; local_rsp_idx = '0;
    for (int i = 0; i < INFLIGHT; i++)
      if (rstate[i] == S_LWAIT && r_wtxn[i] == local_rsp_i.txn_id && !local_rsp_match) begin
        local_rsp_match = 1'b1; local_rsp_idx = SW'(i);
      end
  end
  assign local_rsp_ready_o = rst_n;

  // Absorbed external bytes: a cancelled inbound response arriving on the
  // wire, or parked in a transfer register whose local write a cancel
  // retracted before acceptance. A retraction never coincides with the
  // request's own handshake (a marked record is not presented).
  always_comb begin
    absorb_n = 0;
    retract_n = 0;
    for (int i = 0; i < INFLIGHT; i++) begin
      retract_evt[i] = (rstate[i] == S_LREQ) && tk_marked[i]
                       && !(local_req_fire && lreq_pick == SW'(i));
      absorb_evt[i] = ((rstate[i] == S_WAIT) && rsp_fire && rsp_match
                       && rsp_idx == SW'(i) && (mem_rsp_i.status == 32'd0)
                       && r_dir_in[i] && tk_marked[i])
                      || (retract_evt[i] && r_dir_in[i]);
      absorb_n = absorb_n + int'(absorb_evt[i]);
      retract_n = retract_n + int'(retract_evt[i]);
    end
  end

  always_comb begin
    settle_valid = 1'b0; settle_slot = '0; release_valid = 1'b0; release_slot = '0;
    for (int i = 0; i < INFLIGHT; i++) begin
      if (rstate[i] == S_DONE && !r_settled_cmd[i] && !settle_valid) begin
        settle_valid = 1'b1; settle_slot = SW'(i);
      end
      if (rstate[i] == S_DONE && r_settled_cmd[i] && !release_valid) begin
        release_valid = 1'b1; release_slot = SW'(i);
      end
    end
  end

  // Entry j belongs to owner `o`: the exact provenance triple.
  function automatic logic bind_owner_is(input int j, input mfe_binding_owner_t o);
    return bind_ctx[j] == o.ctx_slot && bind_cgen[j] == o.ctx_generation &&
           bind_arena[j] == o.arena_generation;
  endfunction

  // Entry j is the one record `slot` names: its binding AND its provenance.
  function automatic logic bind_entry_of(input int j, input int slot);
    return bind_id[j] == r_bid[slot] && bind_gen[j] == r_bgen[slot] &&
           bind_ctx[j] == r_ctx[slot] && bind_cgen[j] == r_cgen[slot] &&
           bind_arena[j] == r_arena[slot];
  endfunction

  // A live record still carries owner `o`: that Task is not drained, so
  // none of its entries may be released under it.
  function automatic logic bind_owner_busy(input mfe_binding_owner_t o);
    logic busy;
    busy = 1'b0;
    for (int i = 0; i < INFLIGHT; i++)
      if (rstate[i] != S_FREE && r_ctx[i] == o.ctx_slot && r_cgen[i] == o.ctx_generation &&
          r_arena[i] == o.arena_generation)
        busy = 1'b1;
    return busy;
  endfunction

  // The matched local retire of rel_i: every live entry of exactly that owner
  // clears at this edge, or none of them does when the owner still has a live
  // record (the retire is refused whole and counted).
  always_comb begin
    rel_hit = 1'b0;
    for (int j = 0; j < BINDINGS; j++)
      if (bind_live_gated[j] && bind_owner_is(j, rel_i)) rel_hit = 1'b1;
    rel_refused = rel_hit && bind_owner_busy(rel_i);
    rel_clear_n = 0;
    for (int j = 0; j < BINDINGS; j++) begin
      rel_clear[j] = rel_valid_i && !rel_refused && bind_live_gated[j] &&
                     bind_owner_is(j, rel_i);
      if (rel_clear[j]) rel_clear_n++;
    end
  end

  function automatic logic [3:0] auth_code(input int slot);
    logic [3:0] code;
    int bi;
    code = ERR_NONE;
    bi = -1;
    for (int j = 0; j < BINDINGS; j++)
      if (bind_live_gated[j] && bind_entry_of(j, slot) && bi < 0)
        bi = j;
    if (bi < 0) code = ERR_BINDING;
    else begin
      if (r_dir_in[slot] ? !bind_r[bi] : !bind_w[bi]) code = ERR_PERMISSION;
      if (code == ERR_NONE &&
          (mfe_extent_t'(r_boff[slot]) > bind_size[bi] ||
           mfe_extent_t'(r_bytes[slot]) > bind_size[bi] - mfe_extent_t'(r_boff[slot])))
        code = ERR_RANGE;
    end
    if (code == ERR_NONE && (r_local[slot] > 32'(LOCAL_BYTES) ||
        r_bytes[slot] > 32'(LOCAL_BYTES) - r_local[slot])) code = ERR_RANGE;
    if (code == ERR_NONE && r_bytes[slot] == 32'd0) code = ERR_RANGE;
    return code;
  endfunction

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      next_wtxn <= 32'd1;
      sent <= 64'd0; rsps <= 64'd0; acks <= 64'd0; absorbed <= 64'd0; stale_rsp <= 64'd0;
      local_sent <= 64'd0; local_rsps <= 64'd0; local_stale <= 64'd0;
      local_fault <= 64'd0; local_retracted <= 64'd0;
      term_parked <= 1'b0; term_parked_idx <= '0;
      lreq_parked <= 1'b0; lreq_parked_idx <= '0;
      for (int i = 0; i < INFLIGHT; i++) begin
        rstate[i] <= S_FREE;
        r_src_kind[i] <= KIND_LOCAL; r_dst_kind[i] <= KIND_LOCAL; r_dir_in[i] <= 1'b0;
        r_bid[i] <= 32'd0; r_bgen[i] <= 32'd0; r_boff[i] <= 32'd0; r_bytes[i] <= 32'd0;
        r_local[i] <= 32'd0; r_moved[i] <= 32'd0; r_seglen[i] <= 32'd0; r_wtxn[i] <= 32'd0;
        r_ctx[i] <= 32'd0; r_cgen[i] <= 32'd0; r_arena[i] <= 32'd0; r_scope[i] <= 32'd0;
        r_stage[i] <= '0;
        r_final[i] <= MFE_COMPLETED; r_wirefinal[i] <= MFE_COMPLETED; r_err[i] <= ERR_NONE;
        r_after[i] <= GO_DONE; r_settled_cmd[i] <= 1'b0;
      end
      for (int j = 0; j < BINDINGS; j++) begin
        bind_live_gated[j] <= 1'b0; bind_id[j] <= 32'd0; bind_gen[j] <= 32'd0;
        bind_size[j] <= '0; bind_r[j] <= 1'b0; bind_w[j] <= 1'b0;
        bind_ctx[j] <= 32'd0; bind_cgen[j] <= 32'd0; bind_arena[j] <= 32'd0;
      end
      bind_released <= 64'd0; bind_refused <= 64'd0;
    end else begin
      // A new entry is written only for a presentation that is not an exact
      // re-presentation, and only into a free entry (never over a live one).
      if (bind_valid_i && bind_ready_o && !bind_same) begin
        bind_live_gated[bind_pick] <= 1'b1;
        bind_id[bind_pick] <= bind_i.id;
        bind_gen[bind_pick] <= bind_i.generation;
        bind_size[bind_pick] <= bind_i.size;
        bind_ctx[bind_pick] <= bind_i.ctx_slot;
        bind_cgen[bind_pick] <= bind_i.ctx_generation;
        bind_arena[bind_pick] <= bind_i.arena_generation;
        bind_r[bind_pick] <= bind_i.readable;
        bind_w[bind_pick] <= bind_i.writable;
      end
      // Per-Task release on the matched local retire: each owner entry
      // clears unless a live record still uses it; both are counted.
      for (int j = 0; j < BINDINGS; j++)
        if (rel_clear[j]) bind_live_gated[j] <= 1'b0;
      if (rel_clear_n != 0) bind_released <= bind_released + 64'(rel_clear_n);
      if (rel_valid_i && rel_refused) bind_refused <= bind_refused + 64'd1;

      if (desc_valid_i && desc_ready_o) begin
        rstate[desc_pick] <= S_PARSE;
        r_src_kind[desc_pick] <= desc_i.src_kind;
        r_dst_kind[desc_pick] <= desc_i.dst_kind;
        r_bid[desc_pick] <= desc_i.binding_id;
        r_bgen[desc_pick] <= desc_i.binding_generation;
        r_boff[desc_pick] <= desc_i.binding_offset;
        r_local[desc_pick] <= desc_i.local_offset;
        r_bytes[desc_pick] <= desc_i.bytes;
        r_ctx[desc_pick] <= desc_i.ctx_slot;
        r_cgen[desc_pick] <= desc_i.ctx_generation;
        r_arena[desc_pick] <= desc_i.arena_generation;
        r_scope[desc_pick] <= desc_i.scope_epoch;
        r_moved[desc_pick] <= 32'd0;
        r_stage[desc_pick] <= '0;
        r_settled_cmd[desc_pick] <= 1'b0;
        r_err[desc_pick] <= ERR_NONE;
        r_final[desc_pick] <= MFE_COMPLETED;
      end

      for (int i = 0; i < INFLIGHT; i++) begin
        case (rstate[i])
          S_PARSE: begin
            if (r_src_kind[i] == KIND_EXT && r_dst_kind[i] == KIND_LOCAL) begin
              r_dir_in[i] <= 1'b1;
              rstate[i] <= S_AUTHORIZE;
            end else if (r_src_kind[i] == KIND_LOCAL && r_dst_kind[i] == KIND_EXT) begin
              r_dir_in[i] <= 1'b0;
              rstate[i] <= S_AUTHORIZE;
            end else begin
              r_dir_in[i] <= 1'b0;
              r_err[i] <= ERR_KIND;
              r_final[i] <= MFE_FAULTED;
              rstate[i] <= S_DONE;
            end
          end
          S_AUTHORIZE: begin
            if (auth_code(i) != ERR_NONE) begin
              r_err[i] <= auth_code(i);
              r_final[i] <= MFE_FAULTED;
              rstate[i] <= S_DONE;
            end else rstate[i] <= S_SEGMENT;
          end
          S_SEGMENT: begin
            // Cancel observed before this step's request was granted: stop
            // issuing — no write leg and no local leg is accepted after the
            // mark. A completed external write leg already binds the effect
            // (COMPLETED); only a transaction with zero completed write legs
            // may settle ISOLATED.
            if (tk_marked[i]) begin
              r_err[i] <= ERR_NONE;
              r_final[i] <= (!r_dir_in[i] && r_moved[i] != 32'd0)
                            ? MFE_COMPLETED : MFE_ISOLATED;
              rstate[i] <= S_DONE;
            end
            // Otherwise the grant block below moves the lowest record on.
          end
          // External request presented, not yet accepted.
          S_MOVE: begin
            if (mem_fire && req_pick == SW'(i)) rstate[i] <= S_WAIT;
            else if (tk_marked[i]) begin
              // Presented but not accepted: a cancel retracts the request
              // before any handshake. Earlier completed write legs still bind
              // the effect, exactly as in S_SEGMENT.
              r_err[i] <= ERR_NONE;
              r_final[i] <= (!r_dir_in[i] && r_moved[i] != 32'd0)
                            ? MFE_COMPLETED : MFE_ISOLATED;
              rstate[i] <= S_DONE;
            end
          end
          // External request accepted; waiting for its response.
          S_WAIT: begin
            if (rsp_fire && rsp_match && rsp_idx == SW'(i)) begin
              if (mem_rsp_i.status != 32'd0) begin
                r_err[i] <= ERR_MEMORY;
                r_final[i] <= MFE_FAULTED;
                r_wirefinal[i] <= MFE_FAULTED;
                r_after[i] <= GO_DONE;
                rstate[i] <= S_TERM;
              end else if (r_dir_in[i]) begin
                if (tk_marked[i]) begin
                  // Cancelled inbound step: the late data is absorbed, never
                  // delivered, and its wire obligation still gets its ACK.
                  r_err[i] <= ERR_NONE;
                  r_final[i] <= MFE_ISOLATED;
                  r_wirefinal[i] <= MFE_ISOLATED;
                  r_after[i] <= GO_DONE;
                  rstate[i] <= S_TERM;
                end else begin
                  // Park the real external bytes for the real local write.
                  r_stage[i] <= seg_data(mem_rsp_i.data, r_seglen[i]);
                  rstate[i] <= S_LREQ;
                end
              end else begin
                // A real external write completed: the effect happened. A
                // cancelled transaction stops here and reports COMPLETED
                // after this ACK — never a timeout shortcut, never ISOLATED.
                r_moved[i] <= r_moved[i] + r_seglen[i];
                r_wirefinal[i] <= MFE_COMPLETED;
                if (tk_marked[i] || r_moved[i] + r_seglen[i] == r_bytes[i]) begin
                  r_err[i] <= ERR_NONE;
                  r_final[i] <= MFE_COMPLETED;
                  r_after[i] <= GO_DONE;
                end else r_after[i] <= GO_SEG;
                rstate[i] <= S_TERM;
              end
            end
          end
          // Local request presented, not yet accepted.
          S_LREQ: begin
            if (local_req_fire && lreq_pick == SW'(i)) rstate[i] <= S_LWAIT;
            else if (tk_marked[i]) begin
              // Presented but not accepted: a cancel retracts the local leg
              // before any handshake.
              r_err[i] <= ERR_NONE;
              if (r_dir_in[i]) begin
                // Inbound: the parked external response is absorbed, never
                // delivered, and its wire obligation still gets its ACK.
                r_final[i] <= MFE_ISOLATED;
                r_wirefinal[i] <= MFE_ISOLATED;
                r_after[i] <= GO_DONE;
                rstate[i] <= S_TERM;
              end else begin
                // Outbound: nothing was issued for this segment; earlier
                // completed write legs still bind the effect.
                r_final[i] <= (r_moved[i] != 32'd0) ? MFE_COMPLETED : MFE_ISOLATED;
                rstate[i] <= S_DONE;
              end
            end
          end
          // Local request accepted; waiting for its response. The response
          // arrives only once the shared bank completed and released the
          // request, and a mark seen here never cuts that wait short.
          S_LWAIT: begin
            if (local_rsp_fire && local_rsp_match && local_rsp_idx == SW'(i)) begin
              if (r_dir_in[i]) begin
                if (local_rsp_i.status != 4'd0 && !tk_marked[i]) begin
                  // The external bytes could not be stored: FAULTED with the
                  // local status, never invented bytes.
                  r_err[i] <= local_rsp_i.status;
                  r_final[i] <= MFE_FAULTED;
                  r_wirefinal[i] <= MFE_FAULTED;
                  r_after[i] <= GO_DONE;
                  rstate[i] <= S_TERM;
                end else begin
                  r_wirefinal[i] <= (local_rsp_i.status == 4'd0)
                                   ? MFE_COMPLETED : MFE_ISOLATED;
                  if (local_rsp_i.status == 4'd0)
                    r_moved[i] <= r_moved[i] + r_seglen[i];
                  if (tk_marked[i]) begin
                    // Cancelled while the accepted write ran: it finished and
                    // its bytes are physically visible, and the cancelled
                    // inbound transaction still reports ISOLATED.
                    r_err[i] <= ERR_NONE;
                    r_final[i] <= MFE_ISOLATED;
                    r_after[i] <= GO_DONE;
                  end else begin
                    r_err[i] <= ERR_NONE;
                    r_final[i] <= MFE_COMPLETED;
                    r_after[i] <= (r_moved[i] + r_seglen[i] == r_bytes[i])
                                  ? GO_DONE : GO_SEG;
                  end
                  rstate[i] <= S_TERM;
                end
              end else begin
                if (tk_marked[i]) begin
                  // Cancelled: the accepted read finished (no effect) and
                  // its bytes are dropped; no external request is issued.
                  r_err[i] <= ERR_NONE;
                  r_final[i] <= (r_moved[i] != 32'd0) ? MFE_COMPLETED : MFE_ISOLATED;
                  rstate[i] <= S_DONE;
                end else if (local_rsp_i.status != 4'd0) begin
                  // No real local bytes to write: FAULTED with the local
                  // status and zero external requests.
                  r_err[i] <= local_rsp_i.status;
                  r_final[i] <= MFE_FAULTED;
                  rstate[i] <= S_DONE;
                end else begin
                  // Park the real local bytes for the external write.
                  r_stage[i] <= seg_data(local_rsp_i.data, r_seglen[i]);
                  rstate[i] <= S_MOVE;
                end
              end
            end
          end
          S_FREE: begin
            // Allocated only by the descriptor accept above; nothing to do.
          end
          S_TERM: begin
            if (term_ack_fire && term_pick == SW'(i))
              rstate[i] <= r_after[i] ? S_DONE : S_SEGMENT;
          end
          S_DONE: begin
            if (settle_valid && settle_slot == SW'(i)) r_settled_cmd[i] <= 1'b1;
            if (release_valid && release_slot == SW'(i)) rstate[i] <= S_FREE;
          end
          default: rstate[i] <= S_FREE;
        endcase
      end

      // Wire transaction grant: one record per cycle leaves S_SEGMENT with a
      // fresh monotonic id; retracted ids simply leave gaps in the id space.
      // An inbound segment starts on the external channel, an outbound one on
      // the local leg (its bytes must be read before they can be written).
      if (seg_grant_have) begin
        r_wtxn[seg_grant] <= next_wtxn;
        r_seglen[seg_grant] <= (r_bytes[seg_grant] - r_moved[seg_grant] > 32'(LINE_BYTES))
                               ? 32'(LINE_BYTES) : (r_bytes[seg_grant] - r_moved[seg_grant]);
        rstate[seg_grant] <= r_dir_in[seg_grant] ? S_MOVE : S_LREQ;
        next_wtxn <= next_wtxn + 32'd1;
      end
      // Park an offered-but-stalled S_TERM record at the first stalled edge;
      // its own fire releases the park in the same edge that advances the
      // record, so the tracker's ack_slot and the S_TERM advance below always
      // count exactly the offered record. A record that fires in its first
      // offered cycle is never parked, so a continuously high ready keeps the
      // back-to-back ACK rate with no mandatory bubble.
      if (term_ack_fire) begin
        term_parked <= 1'b0;
      end else if (term_ack_valid_o && !term_ack_ready_i) begin
        term_parked <= 1'b1;
        term_parked_idx <= term_pick;
      end
      // Same rule for the local request presenter: parked exactly while it is
      // offered under local_req_ready_i=0, released by a fire, a retraction
      // (valid drops) or the completion of an older outstanding request.
      lreq_parked <= local_req_valid_o && !local_req_ready_i;
      if (local_req_valid_o) lreq_parked_idx <= lreq_pick;

      if (mem_fire) sent <= sent + 64'd1;
      if (rsp_fire) begin
        rsps <= rsps + 64'd1;
        if (!rsp_match) stale_rsp <= stale_rsp + 64'd1;
      end
      if (term_ack_fire) acks <= acks + 64'd1;
      if (local_req_fire) local_sent <= local_sent + 64'd1;
      if (local_rsp_fire) begin
        local_rsps <= local_rsps + 64'd1;
        if (!local_rsp_match) local_stale <= local_stale + 64'd1;
        else if (local_rsp_i.status != 4'd0) local_fault <= local_fault + 64'd1;
      end
      if (absorb_n != 0) absorbed <= absorbed + 64'(absorb_n);
      if (retract_n != 0) local_retracted <= local_retracted + 64'(retract_n);
    end
  end

  always_comb begin
    int n;
    n = 0;
    for (int i = 0; i < INFLIGHT; i++)
      if (rstate[i] != S_FREE) n++;
    outstanding_o = n[$clog2(INFLIGHT+1)-1:0];
  end

  assign sent_o = sent;
  assign rsps_o = rsps;
  assign acks_o = acks;
  assign absorbed_o = absorbed;
  assign stale_rsp_o = stale_rsp;
  assign local_sent_o = local_sent;
  assign local_rsps_o = local_rsps;
  assign local_stale_o = local_stale;
  assign local_fault_o = local_fault;
  assign local_retracted_o = local_retracted;
  assign bind_released_o = bind_released;
  assign bind_release_refused_o = bind_refused;

  transfer_cancel_tracker #(.ENTRIES(INFLIGHT)) u_tracker (
    .clk, .rst_n,
    .alloc_ready_o(tk_alloc_ready), .alloc_valid_i(desc_valid_i),
    .alloc_txn_i(desc_i.txn_id), .alloc_slot_o(tk_alloc_slot),
    .cancel_valid_i(cancel_valid_i), .cancel_txn_i(cancel_txn_i),
    .obligate_valid_i(mem_fire), .obligate_slot_i(req_pick),
    .ack_valid_i(term_ack_fire), .ack_slot_i(term_pick),
    .settle_valid_i(settle_valid), .settle_slot_i(settle_slot),
    .settle_final_i(r_final[settle_slot]), .settle_err_i(r_err[settle_slot]),
    .release_valid_i(release_valid), .release_slot_i(release_slot),
    .term_valid_o(tk_term_valid), .term_ready_i(term_ready_i),
    .term_txn_o(tk_term_txn), .term_final_o(tk_term_final), .term_err_o(tk_term_err),
    .free_o(tk_free), .live_o(tk_live), .marked_o(tk_marked),
    .settled_o(tk_settled), .acks_open_o(tk_acks_open),
    .poisoned_o(poisoned_o), .isolation_failed_i(isolation_failed_i),
    .quiescent_reset_i(quiescent_reset_i),
    .err_code_o(err_code_o), .invariant_error_o(invariant_error_o),
    .terminals_o(tracker_terminals_o), .stale_cancel_o(tracker_stale_cancel_o),
    .refused_o(tracker_refused_o)
  );

  assign desc_ready_o = rst_n && tk_alloc_ready && desc_have;
  assign term_valid_o = tk_term_valid;
  assign term_o = '{txn_id: tk_term_txn, final_state: tk_term_final, error: tk_term_err};

  // Never-happens invariants in green runs; mutants must die on these or on
  // the bench's C032_ASSERT checks.
  always @(posedge clk) begin
    if (rst_n) begin
      if (engine_free_mask != tk_free || tk_live != ~tk_free)
        $error("C032_ASSERT mfe_top engine/tracker occupancy desync %b %b %b",
               engine_free_mask, tk_free, tk_live);
      if (desc_have && tk_alloc_slot != desc_pick)
        $error("C032_ASSERT mfe_top engine/tracker alloc slot desync");
      if (release_valid && (tk_settled[release_slot] !== 1'b1 || tk_acks_open[release_slot] !== 1'b0))
        $error("C032_ASSERT mfe_top release without settlement closure");
      if (seg_grant_have && tk_marked[seg_grant])
        $error("C032_ASSERT mfe_top marked record granted a wire transaction");
      for (int i = 0; i < INFLIGHT; i++)
        for (int j = i + 1; j < INFLIGHT; j++)
          if ((rstate[i] == S_MOVE || rstate[i] == S_WAIT || rstate[i] == S_TERM ||
               rstate[i] == S_LREQ || rstate[i] == S_LWAIT) &&
              (rstate[j] == S_MOVE || rstate[j] == S_WAIT || rstate[j] == S_TERM ||
               rstate[j] == S_LREQ || rstate[j] == S_LWAIT) &&
              r_wtxn[i] == r_wtxn[j])
            $error("C032_ASSERT mfe_top duplicate live wire txn %0d", r_wtxn[i]);
      // Shared-L1 local leg: one accepted request outstanding at most, a
      // request presented only by an unmarked S_LREQ record while none is
      // outstanding, and always inside the authorized Frame-local window.
      lwait_n = 0;
      for (int i = 0; i < INFLIGHT; i++)
        if (rstate[i] == S_LWAIT) lwait_n++;
      if (lwait_n > 1)
        $error("C032_ASSERT mfe_top more than one outstanding local request");
      if (local_req_valid_o &&
          (rstate[lreq_pick] != S_LREQ || tk_marked[lreq_pick] || lreq_busy))
        $error("C032_ASSERT mfe_top local request presented outside its record state");
      if (local_req_valid_o && (local_req_o.length == 32'd0 ||
          local_req_o.length > 32'(LINE_BYTES) || local_req_o.local_offset > 32'(LOCAL_BYTES) ||
          local_req_o.length > 32'(LOCAL_BYTES) - local_req_o.local_offset))
        $error("C032_ASSERT mfe_top local request escapes the Frame-local window");
      // Owner-keyed binding table: at most one live entry per (owner, id,
      // generation); an exact re-presentation writes nothing and a
      // conflicting or stale replay is refused, never duplicated.
      for (int j = 0; j < BINDINGS; j++)
        for (int k = j + 1; k < BINDINGS; k++)
          if (bind_live_gated[j] && bind_live_gated[k] && bind_id[j] == bind_id[k] &&
              bind_gen[j] == bind_gen[k] && bind_ctx[j] == bind_ctx[k] &&
              bind_cgen[j] == bind_cgen[k] && bind_arena[j] == bind_arena[k])
            $error("C032_ASSERT mfe_top duplicate live binding owner key");
    end
  end
endmodule
