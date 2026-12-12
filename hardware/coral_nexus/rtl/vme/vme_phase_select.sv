// T002 permits at most four physical instances and at most two per phase.
// The caller masks out nonexistent instances. Return no prefix on a short grant.
`timescale 1ns/1ps
module vme_phase_select (
  input wire [3:0] free_i,
  input wire two_i,
  output wire [3:0] slot0_o, slot1_o
);
  wire [3:0] first = free_i & (~free_i + 4'd1);
  wire [3:0] rest = free_i ^ first;
  wire [3:0] second = rest & (~rest + 4'd1);
  assign slot0_o = (two_i && second == 0) ? 4'b0 : first;
  assign slot1_o = two_i ? second : 4'b0;
endmodule
