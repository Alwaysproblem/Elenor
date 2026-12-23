// V4-24a: Purely combinational supply-hint and bounded-streak update leaf.
// Wired directly inside cu_v4_supply_arb.sv (under CN_CU_V4_EXEC && CN_CU_MULTI).
// Zero clock, zero state, Verilog-2005 for LeanHardware v2lean import.
// Moore separation: hint_valid_o and hint_ctx_o depend strictly on registered
// state inputs (enable_i, clear_i, c0_behind_i, c1_behind_i, streak_ctx_i,
// streak_at_max_i) and are structurally independent of (both_ready_i, accept_i,
// accept_ctx_i), guaranteeing zero combinational loop across u_core.
module cu_v4_supply_arb_gate (
  input  wire enable_i,
  input  wire both_ready_i,
  input  wire c0_behind_i,
  input  wire c1_behind_i,
  input  wire streak_ctx_i,
  input  wire streak_at_max_i,
  input  wire accept_i,
  input  wire accept_ctx_i,
  input  wire clear_i,
  output wire hint_valid_o,
  output wire hint_ctx_o,
  output wire next_streak_reset_o,
  output wire next_streak_inc_o,
  output wire next_streak_load1_o,
  output wire next_streak_ctx_o
);
  wire want_valid;
  wire want_ctx;
  wire want_eq_streak;
  wire capped;
  wire contested_accept;
  wire same_ctx;

  assign want_valid = enable_i & (~clear_i) & (c0_behind_i ^ c1_behind_i);
  assign want_ctx = c1_behind_i;
  assign want_eq_streak = ~(want_ctx ^ streak_ctx_i);
  assign capped = streak_at_max_i & want_eq_streak;

  assign hint_valid_o = want_valid & (~capped);
  assign hint_ctx_o = hint_valid_o & want_ctx;

  assign next_streak_reset_o = clear_i | (~enable_i);
  assign contested_accept = (~next_streak_reset_o) & both_ready_i & accept_i;
  assign same_ctx = ~(accept_ctx_i ^ streak_ctx_i);

  assign next_streak_load1_o = contested_accept & (~same_ctx);
  assign next_streak_inc_o = contested_accept & same_ctx & (~streak_at_max_i);
  assign next_streak_ctx_o = (next_streak_load1_o & accept_ctx_i) |
                             ((~next_streak_load1_o) & streak_ctx_i);
endmodule
