// c040_endpoint_pkg.sv — C040a (W1-03) shared types of the Tile CTRL/EVENT
// endpoint.
//
// Three groups of names, each with ONE authority that is not this file:
//   * L_*  — the command opcodes and reply codes of rtl/memory/arena_ledger.sv
//            and its Context states. arena_ledger keeps them as private
//            localparams; the endpoint drives that command port, so the same
//            values are restated here. They are the C029 interface, not a
//            second encoding: a mismatch is caught by the bench, which watches
//            the real ledger react to them.
//   * OUT_* / WHY_* — the sealed C017 wire enums ack_outcome and wait_reason
//            (protocol/generated/cn_messages.h). The generated cn_offsets.svh
//            carries layout constants only.
//   * the rest — endpoint-private receipts. Nothing here is a wire field or a
//            silicon width: every container is the C017 64-bit transport word.
`timescale 1ns/1ps
package c040_endpoint_pkg;
  import c033_event_pkg::*;

  // ---- arena_ledger command opcodes (arena_ledger.sv `localparam logic [3:0]`) ----
  localparam logic [3:0] L_NONE = 4'hF; // no request pending on a ticket
  localparam logic [3:0] L_HOLD = 4'd0, L_PREPARE = 4'd1, L_COMMIT = 4'd2,
    L_COMPENSATE = 4'd3, L_RETIRE = 4'd10, L_COMPLETION_ACK = 4'd11;

  // ---- arena_ledger reply codes (`localparam logic [6:0]`) ----
  localparam logic [6:0] L_OK = 7'd0, L_COMPENSATED = 7'd1, L_RETIRED = 7'd2,
    L_BAD_STATE = 7'd5, L_STALE = 7'd6, L_WAIT_CAPACITY = 7'd12,
    L_WAIT_FRAGMENTATION = 7'd13;

  // ---- arena_ledger Context states (dbg_ctx_state) ----
  localparam logic [1:0] LC_FREE = 2'd0, LC_HELD = 2'd1, LC_BOUND = 2'd2,
    LC_COMPLETE = 2'd3;

  // ---- sealed C017 wire values (cn_messages.h) ----
  localparam word_t OUT_HOLD_READY = 64'd0, OUT_ACCEPTED = 64'd1, OUT_WAIT = 64'd2,
    OUT_FAULT = 64'd3, OUT_STALE = 64'd4, OUT_COMPENSATED = 64'd5;
  // Enum ordinals, not the optional ACK field encoding: WAIT writes ordinal
  // + 1; every non-WAIT ACK writes 0 (NONE), as the C017 codec requires.
  localparam word_t WHY_CAPACITY = 64'd0, WHY_FRAGMENTATION = 64'd1,
    WHY_SLOT = 64'd2, WHY_CONTROL = 64'd3, WHY_CONTEXT_LIMIT = 64'd4;

  // ---- endpoint-private receipts riding a queued T2G frame ----
  // A frame is identified by the event that produced it, never re-decoded from
  // its bytes at the fire edge: a replayed FINAL gets a plain re-ACK (K_NONE),
  // so no duplicate frame can ever repeat a side effect.
  typedef enum logic [2:0] {
    K_NONE = 3'd0,      // no side effect at the fire
    K_FINAL_ACCEPT,     // this ACK(TASK_COMMIT_FINAL, ACCEPTED) fire starts the Task
    K_COMPLETION,       // this TASK_COMPLETION fire owes the ledger COMPLETION_ACK
    K_PHASE,            // PHASE_SIGNAL byte owed until the frame fires
    K_REPORT,           // RESOURCE_UPDATE; rpt names the ledger operation behind it
    K_RETIRE_READY,     // external RETIRE_READY fire, not an internal FIFO enqueue
    K_RESET_ACK        // the epoch owner advances only on its external ACK fire
  } frame_kind_t;

  typedef enum logic [2:0] {
    RPT_NONE = 3'd0,
    RPT_HOLD,           // real HOLD taken:              version+1, Arena 0
    RPT_FINAL,          // real COMMIT (FINAL) done:     version+1, the Arena gen
    RPT_ROLLBACK,       // real COMPENSATE (release):    version+1, Arena 0
    RPT_STALE           // no operation: current version, the slot's last Arena
  } report_kind_t;

  // Ticket index tag width (TICKET_ENTRIES <= 64).
  localparam int unsigned TIX_W = 6;

  typedef struct packed {
    logic [1087:0] frame; // 17 x 64-bit words, header included; word 2 = message_seq
    logic [4:0] words;    // words actually on the link, header included
    logic [TIX_W-1:0] tix;
    logic [2:0] kind;     // frame_kind_t
    logic [2:0] rpt;      // report_kind_t, only for K_REPORT
  } t2g_entry_t;

  // One admission/retirement transaction of this Tile. PLANNED takes no
  // resource. HOLDING..BOUND own exactly one Context slot reservation; the
  // slot stays owned until the ledger consumed the terminal (COMPLETION_ACK).
  typedef enum logic [3:0] {
    T_FREE = 4'd0,
    T_PLANNED,     // TASK_PLAN accepted: metadata only
    T_HOLDING,     // ledger HOLD in flight
    T_HELD,        // reservation established; launch binding open
    T_PREPARING,   // TASK_BIND taken; ledger PREPARE (real Frame layout) in flight
    T_BOUND,       // launch table closed and the Frame prepared; FINAL may come
    T_COMMITTING,  // TASK_COMMIT_FINAL taken; ledger COMMIT in flight
    T_AUTHORIZED,  // ledger COMMIT done: irrevocable, Arena gen known; FINAL ACK owed
    T_RUNNING,     // terminal store accepted START (the Task is live)
    T_RECLAIMING   // RETIRE authority matched .. TASK_COMPLETION fired
  } ticket_state_t;

  // One immutable launch descriptor record (one TASK_BIND_DESC frame), stored
  // per Context slot in index order. A record is the Task's: it is written
  // once and never changed or removed before the slot is held again.
  typedef struct packed {
    word_t bytes;
    word_t frame_offset;
    word_t binding_bytes;
    word_t binding_offset;
    word_t binding_generation;
    word_t binding_id;
    logic writable;
    logic readable;
    logic dir_in;
  } launch_desc_t;

  // Wraparound-safe extent proof on uint64: `offset + bytes <= limit` without
  // ever forming the wrapping addition. `bytes <= limit` is proven BEFORE
  // `limit - bytes` exists, so no huge offset or length wraps into a legal
  // extent.
  function automatic logic extent_fits(input word_t bytes, input word_t offset, input word_t limit);
    if (bytes > limit) return 1'b0;
    return offset <= limit - bytes;
  endfunction
endpackage
