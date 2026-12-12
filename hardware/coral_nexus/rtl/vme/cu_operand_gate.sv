// A 16x16 TK2 step consumes two full rows on each side. The final
// consumer keeps its group until the matching VMERT, not just RS pop.
`timescale 1ns/1ps
module cu_operand_gate (
  input wire live_i, match_i, valid_a0_i, valid_a1_i, valid_b0_i, valid_b1_i,
  input wire last_pending_i, kill_i, commit_match_i,
  output wire ready_o, release_o
);
  wire complete = valid_a0_i && valid_a1_i && valid_b0_i && valid_b1_i;
  assign ready_o = live_i && match_i && complete && !last_pending_i && !kill_i;
  assign release_o = live_i && last_pending_i && commit_match_i;
endmodule
