// V4-10: combinational cross-path scalar <-> vector ordering gate for one
// (candidate, other) pair. Inputs are live, register-derived facts for the
// SAME Context. Started multi-compound accesses (cand_started_i == 1) always
// drain and are never blocked. Read-after-Read and disjoint bytes advance.
module cu_v4_cross_order_gate (
  input  wire        cand_live_i,
  input  wire        cand_started_i,
  input  wire        cand_write_i,
  input  wire [15:0] cand_gen_i,
  input  wire [31:0] cand_seq_i,
  input  wire        other_live_i,
  input  wire        other_write_i,
  input  wire [15:0] other_gen_i,
  input  wire [31:0] other_seq_i,
  input  wire        overlap_i,
  output wire        block_o
);
  wire [31:0] seq_diff = cand_seq_i - other_seq_i;
  wire other_older = (seq_diff != 32'd0) && !seq_diff[31];
  wire same_gen = (cand_gen_i == other_gen_i);
  wire rw_hazard = cand_write_i || other_write_i;
  assign block_o = cand_live_i && !cand_started_i && other_live_i &&
                   same_gen && other_older && rw_hazard && overlap_i;
endmodule
