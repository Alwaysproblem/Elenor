// Internal V4 unified external/local source-lock datapath types (not serialized PROGRAM fields).
// Leaves cu_r5_slice.svh 100% byte-identical for legacy R5 compatibility.
`ifndef CN_V4_SLICE_TYPES
`define CN_V4_SLICE_TYPES
`timescale 1ns/1ps
package cu_v4_slice_pkg;
  localparam int MAX_LOCKS = 32;
  typedef struct packed {
    logic        valid;
    logic        producer_kind;       // 0 = external_move, 1 = local_frame
    logic [4:0]  producer_ref;        // action index (kind 0) or writable view index (kind 1)
    logic [4:0]  view_idx;            // readable view index
    logic [4:0]  move_event;          // actions[producer_ref].event (kind 0)
    logic        is_dynamic;          // actions[producer_ref].dynamic_range (kind 0)
    logic [31:0] frame_offset;        // Frame-relative byte offset start
    logic [31:0] byte_length;         // byte length (> 0)
    logic [31:0] depends_mask;        // W6 event mask required before consumption
    logic [9:0]  consumer_mask;       // chains[0..9] referencing this lock
    logic [19:0] consumer_sides;      // bit (2*c + side) set iff (chain c, side) uses this lock
    logic [36:0] expected_reads;      // total active K-row handoffs across all consumers
    logic [9:0]  phase_mask;          // phases owning consumer chains of this lock
    logic [5:0]  max_phase;           // maximum phase ordinal among consumers
    logic [3:0]  first_chain;         // lowest chain ordinal in consumer_mask
    logic [31:0] writer_base;         // views[producer_ref].offset (kind 1) or actions[ref].frame_offset (kind 0)
    logic [31:0] writer_len;          // views[producer_ref].byte_length (kind 1) or actions[ref].byte_length (kind 0)
    logic [31:0] writer_pc_begin;     // views[producer_ref].pc_begin (kind 1)
    logic [31:0] writer_pc_end;       // views[producer_ref].pc_end (kind 1)
    logic [31:0] temporal_excl_mask;  // overlapping temporally exclusive locks (causal or dynamic/local identical span)
  } v4_source_lock_t;

  typedef struct packed {
    logic       a_kind;
    logic [4:0] a_lock;
    logic       b_kind;
    logic [4:0] b_lock;
    logic       first_group;
  } v4_chain_bind_t;
endpackage
`endif
