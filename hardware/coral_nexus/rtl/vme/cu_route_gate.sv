// Per-Context T002 r3 selector. Expose the reserved route during stalls;
// only an actual E2 transfer can consume or reject a parent.
`timescale 1ns/1ps
module cu_route_gate (
  input wire [3:0] mask_i,
  input wire armed_i, bound_i, accept_i,
  output wire [3:0] route_o,
  output wire consume_o, reject_o
);
  wire unique_route = (mask_i != 0) && ((mask_i & (mask_i - 4'd1)) == 0);
  wire allowed = armed_i && bound_i && unique_route;
  assign route_o = allowed ? mask_i : 4'b0;
  assign consume_o = accept_i && allowed;
  assign reject_o = accept_i && !allowed;
endmodule
