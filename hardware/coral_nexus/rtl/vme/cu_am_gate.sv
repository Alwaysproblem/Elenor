// One physical AM. A committed seed enables the K chain. An accepted
// drain fences later MACs; handing off the last word is not a W6 release.
`timescale 1ns/1ps
module cu_am_gate (
  input wire live_i, same_i, seeded_i, accumulated_i, draining_i, pending_i,
  input wire output_done_i, release_i, kill_i,
  output wire seed_o, mac_o, drain_o, free_o
);
  wire active = live_i && same_i && seeded_i && !kill_i;
  assign seed_o = !live_i && !kill_i;
  assign mac_o = active && !draining_i;
  assign drain_o = active && accumulated_i && !pending_i && !output_done_i;
  assign free_o = live_i && !pending_i && output_done_i && release_i;
endmodule
