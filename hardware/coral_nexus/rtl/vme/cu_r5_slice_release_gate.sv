// The final return alone is insufficient while other accepted users are live.
`timescale 1ns/1ps
module cu_r5_slice_release_gate (
  input wire live_i, kill_i, last_pending_i, final_seen_i, other_refs_i,
  output wire release_o
);
  assign release_o = live_i && !kill_i && last_pending_i && final_seen_i && !other_refs_i;
endmodule
