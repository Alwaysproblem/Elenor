// Pure Verilog-2005 combinational leaf for Card V4-13 (P1-04 / CU-04):
// N=1 selector-less dual-AM-bank parent chain selection gate.
//
// Enforces:
//   1. Unconditional refusal of any SELECT attempt on N=1 (`select_attempt_i`).
//   2. Live lease + aligned valid PC gating (`live_lease_i && pc_valid_i`).
//   3. Closing-bank exclusion (`open && !closing`).
//   4. Same-ordinal conflict refusal (`open0 && open1 && ord0 == ord1`).
//   5. Strict uniqueness (`elig0 ^ elig1`); ambiguous dual hits refuse cleanly.
//   6. Zero-leakage outputs whenever `match_valid_o == 0`.
`timescale 1ns/1ps
module cu_v4_n1_select_gate (
  input  wire        live_lease_i,
  input  wire        pc_valid_i,
  input  wire        select_attempt_i,
  input  wire        open0_i,
  input  wire        open1_i,
  input  wire        closing0_i,
  input  wire        closing1_i,
  input  wire [5:0]  ord0_i,
  input  wire [5:0]  ord1_i,
  input  wire [31:0] txn0_i,
  input  wire [31:0] txn1_i,
  input  wire        hit0_i,
  input  wire        hit1_i,
  output wire        match_valid_o,
  output wire        bank_o,
  output wire [5:0]  chain_o,
  output wire [31:0] txn_o,
  output wire        ambiguous_o,
  output wire        unmatched_o,
  output wire        select_fault_o
);
  wire elig0;
  wire elig1;
  wire same_ord;
  wire u0;
  wire u1;

  assign select_fault_o = select_attempt_i;

  assign elig0 = live_lease_i & pc_valid_i & (~select_attempt_i) &
                 open0_i & (~closing0_i) & hit0_i;
  assign elig1 = live_lease_i & pc_valid_i & (~select_attempt_i) &
                 open1_i & (~closing1_i) & hit1_i;

  assign same_ord = open0_i & open1_i & (ord0_i == ord1_i);

  assign ambiguous_o = (~select_attempt_i) & ((elig0 & elig1) | same_ord);

  assign u0 = elig0 & (~elig1) & (~same_ord);
  assign u1 = elig1 & (~elig0) & (~same_ord);

  assign match_valid_o = u0 | u1;
  assign bank_o        = u1;
  assign chain_o       = u1 ? ord1_i : (u0 ? ord0_i : 6'd0);
  assign txn_o         = u1 ? txn1_i : (u0 ? txn0_i : 32'd0);
  assign unmatched_o   = (~match_valid_o) & (~ambiguous_o) & (~select_attempt_i);
endmodule
