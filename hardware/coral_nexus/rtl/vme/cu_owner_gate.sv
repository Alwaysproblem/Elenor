// Only the named Context's committed obligations feed these predicates.
// The previous endpoint terminal blocks re-entry, not its own delivery.
`timescale 1ns/1ps
module cu_owner_gate (
  input wire mfe_busy_i, lsu_busy_i, vec_busy_i,
  input wire engine_busy_i, operand_busy_i, ledger_busy_i, w6_busy_i,
  input wire endpoint_busy_i, backend_busy_i, cancel_i, stop_i, visible_i,
  output wire late_closed_o, drained_o, finish_o, reuse_o
);
  assign late_closed_o = !mfe_busy_i && !lsu_busy_i && !vec_busy_i;
  assign drained_o = late_closed_o && !engine_busy_i && !operand_busy_i &&
                     !ledger_busy_i && !w6_busy_i && !backend_busy_i;
  assign finish_o = drained_o && (cancel_i || (stop_i && visible_i));
  assign reuse_o = drained_o && !endpoint_busy_i;
endmodule
