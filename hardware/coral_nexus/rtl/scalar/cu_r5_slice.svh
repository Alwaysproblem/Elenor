// Internal C2 datapath types, not serialized PROGRAM fields. The Task owner,
// program epoch and Frame generation remain pinned by W1 until operand closure.
`ifndef CN_R5_SLICE_TYPES
`define CN_R5_SLICE_TYPES
`timescale 1ns/1ps
package cu_r5_slice_pkg;
  localparam int MAC_RECEIPTS = 32;
  typedef struct packed {
    logic [31:0] base, stride, pc_begin, pc_end;
    logic [5:0] bytes;
    logic writable;
    logic [31:0] view_begin, view_end;
  } side_t;
  typedef struct packed {
    logic valid, slot;
    logic [5:0] phase;
    logic [31:0] k;
    logic [5:0] slice_k;
    side_t [1:0] src; // A = 0, B = 1; base is a Frame-relative byte offset
  } source_t;
  typedef struct packed {
    logic [63:0] phase, incarnation;
    logic [31:0] slice_index;
    logic [5:0] block_id;
    logic slot;
    logic [5:0] rows;
  } fragment_t;
  typedef struct packed {
    logic [3:0] route; // nonzero only on a matched response offer
    logic ctx;
    logic [15:0] gen;
    fragment_t fragment;
    logic [31:0] txn, seq;
    logic side;
    logic [4:0] row_index;
    logic [5:0] bytes;
    logic [255:0] data;
  } fill_t;
  typedef struct packed {
    logic [3:0] route; // nonzero only on an accepted, checked MAC settlement
    logic preload;
    logic [63:0] tag;
    fragment_t fragment;
    logic [31:0] txn;
    logic [4:0] row_index;
    logic tk2;
  } mac_t;
  typedef struct packed {
    logic [1:0] stream, cancel;
    logic [1:0][63:0] phase;
    fill_t fill;
    mac_t [3:0] mac;
  } supply_t;
  typedef struct packed {
    logic ready;
    logic [3:0] busy, fault;
  } reply_t;
endpackage
`endif
