// c032_mfe_pkg.sv — C032 private MFE transport types.
//
// Geometry/capacity are sealed-input consumers in c029_params_pkg; these
// structs and codes are not a new wire/silicon ABI. The error-code space is
// shared with transfer_cancel_tracker.sv by value; see CODE_* localparams
// there. Wire field widths are transport containers, not frozen silicon
// widths; terminal_state encoding follows wire.py
// [COMPLETED, ISOLATED, FAULTED].
//
// C040d: the MFE owns no local memory. The local leg of every segment is a
// request/response on mfe_local_req_t / mfe_local_rsp_t to the shared-L1
// adapter (rtl/memory/mfe_l1_port.sv), which drives the same real l1_bank
// bytes the scalar LSU uses. No copy bridge and no shadow array exists.
`timescale 1ns/1ps
package c032_mfe_pkg;
  import c029_params_pkg::*;

  localparam logic [1:0] MFE_COMPLETED = 2'd0, MFE_ISOLATED = 2'd1, MFE_FAULTED = 2'd2;

  localparam logic [3:0] ERR_NONE = 4'd0, ERR_RANGE = 4'd1, ERR_PERMISSION = 4'd2,
    ERR_BINDING = 4'd3, ERR_KIND = 4'd4, ERR_MEMORY = 4'd5,
    ERR_DUPLICATE_TERMINAL = 4'd6, ERR_TERMINAL_AFTER_RELEASE = 4'd7,
    ERR_DUPLICATE_RELEASE = 4'd8, ERR_RELEASE_WITHOUT_ACK = 4'd9,
    ERR_RELEASE_EARLY = 4'd10, ERR_PROTOCOL = 4'd11, ERR_RESET = 4'd12,
    // C040d local-leg code: a local read named never-written shared-L1 bytes
    // (c031_lsu_pkg SPM_STS_UNINITIALIZED by value). 1/3/5 of the local
    // status arrive as ERR_RANGE/ERR_BINDING/ERR_MEMORY unchanged.
    ERR_UNINITIALIZED = 4'd13;

  localparam logic [1:0] KIND_LOCAL = 2'd0, KIND_EXT = 2'd1;
  localparam int unsigned MFE_INFLIGHT = 4;

  // One direct-move descriptor = one transaction. local_offset is the byte
  // offset in the Frame-local arena; the installed shared-L1 placement
  // resolves it to bank bytes (never a Tile address). The binding tuple
  // addresses the external leg. ctx/arena/scope provenance rides every
  // external request and every local request.
  typedef struct packed {
    logic [31:0] txn_id;
    logic [1:0] src_kind, dst_kind;
    logic [31:0] binding_id, binding_generation, binding_offset, local_offset, bytes;
    logic [31:0] ctx_slot, ctx_generation, arena_generation, scope_epoch;
  } mfe_desc_t;

  // Owner of an installed binding: the exact provenance every descriptor of
  // one Task carries (mfe_desc_t ctx_slot / ctx_generation /
  // arena_generation, i.e. the installed placement's generations). A matched
  // local retire names the same triple to release that Task's entries.
  typedef struct packed {
    logic [31:0] ctx_slot, ctx_generation, arena_generation;
  } mfe_binding_owner_t;

  // Immutable binding metadata installed by the Frame/descriptor owner. The
  // entry is owner-keyed (C041): it authorizes (id, generation) only for a
  // descriptor carrying exactly this owner, a second Context may hold its
  // own independently permitted entry for the same read-only view, and only
  // the matched, already-drained local retire of this owner releases it.
  // N1 accepts a 32-bit offset to the last byte, so the exclusive extent can be 2^32.
`ifdef CN_CU_EXEC_N1
  typedef logic [32:0] mfe_extent_t;
`else
  typedef logic [31:0] mfe_extent_t;
`endif
  typedef struct packed {
    logic [31:0] id, generation;
    mfe_extent_t size;
    logic [31:0] ctx_slot, ctx_generation, arena_generation;
    logic readable, writable;
  } mfe_binding_t;

  // C023 external channel field set (C031 outbridge / memory_service), plus
  // `write` (== MEM_OP_WRITE) and the payload that travels on the service
  // channel for writes.
  typedef struct packed {
    logic [31:0] txn_id, slice_id, slice_count;
    logic [31:0] binding_id, binding_generation, binding_offset, length;
    logic [31:0] ctx_slot, ctx_generation, arena_generation, scope_epoch;
    logic write;
    logic [LINE_BYTES*8-1:0] payload;
  } mfe_mem_req_t;
  typedef struct packed {
    logic [31:0] txn_id, slice_id, binding_generation, status;
    logic [LINE_BYTES*8-1:0] data;
  } mfe_mem_rsp_t;

  typedef struct packed {
    logic [31:0] txn_id, slice_id, slice_count;
    logic [1:0] final_state;
  } mfe_term_ack_t;

  typedef struct packed {
    logic [31:0] txn_id;
    logic [1:0] final_state;
    logic [3:0] error;
  } mfe_terminal_t;

  // C040d shared-L1 local leg (parent integration contract,
  // c040d-shared-l1-contract.md). One request = one segment leg of at most
  // LINE_BYTES bytes, resolved against the installed Frame placement:
  // ctx_slot/ctx_generation/arena_generation must match it and
  // local_offset + length must lie inside its reserved bytes.
  //   * txn_id is the MFE wire-segment transaction identity of the leg (the
  //     same id the external MEM_REQ of that segment carries); no new op
  //     encoding. The response echoes it.
  //   * length is 1..LINE_BYTES. write=1 carries the bytes to store in data;
  //     write=0 reads them back in the response. Empty upper data bytes are
  //     zero padded by the sender and are never addressable.
  //   * status 0 = complete (a write is stored, visible and its bank holder
  //     released; a read returned only really written bytes); any nonzero
  //     value is a fault and the data field is never valid invented bytes.
  typedef struct packed {
    logic [31:0] txn_id, ctx_slot, ctx_generation, arena_generation, local_offset, length;
    logic write;
    logic [LINE_BYTES*8-1:0] data;
  } mfe_local_req_t;
  typedef struct packed {
    logic [31:0] txn_id;
    logic [3:0] status;
    logic [LINE_BYTES*8-1:0] data;
  } mfe_local_rsp_t;
endpackage
