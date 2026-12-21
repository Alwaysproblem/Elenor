// V4-16: Purely combinational Layer-1 late-echo & generation-barrier classifier leaf.
// Wired directly into tile_ctrl_endpoint.sv (under CN_CU_V4_EXEC) on the inbound
// CN_MSG_CANCEL_TASK and CN_MSG_RETIRE dispatch paths.
// Zero clock, zero state, Verilog-2005 for LeanHardware v2lean import.
module cu_v4_late_echo_gate (
  input  wire msg_valid_i,
  input  wire is_retire_i,
  input  wire root_eq_launch_i,
  input  wire ticket_found_i,
  input  wire slot_eq_i,
  input  wire ctx_gen_eq_i,
  input  wire state_auth_i,
  input  wire state_live_i,
  input  wire retire_meta_ok_i,
  output wire cancel_latch_o,
  output wire cancel_live_ep_o,
  output wire cancel_stale_or_conflict_ep_o,
  output wire retire_allow_o,
  output wire retire_drop_o,
  output wire no_live_effect_o
);
  wire exact_match;
  assign exact_match = root_eq_launch_i & ticket_found_i & slot_eq_i & ctx_gen_eq_i;

  // Matched pre-START authorized ticket: latch cancel locally (never route to reset_endpoint).
  assign cancel_latch_o = msg_valid_i & (~is_retire_i) & exact_match & state_auth_i;

  // Matched live (RUNNING/RECLAIMING) ticket: route exact ticket owner to reset_endpoint.
  assign cancel_live_ep_o =
      msg_valid_i & (~is_retire_i) & exact_match & state_live_i & (~state_auth_i);

  // Settled old-gen, unmatched, bad-root, or conflicting-slot/gen CANCEL_TASK:
  // route wire owner to reset_endpoint so CC_STALE / CC_CONFLICT are hardware-classified
  // and counted without affecting any live newer-generation Task.
  // Matched pre-FINAL tickets (!state_auth_i & !state_live_i) remain silent no-ops.
  assign cancel_stale_or_conflict_ep_o =
      msg_valid_i & (~is_retire_i) &
      ((~ticket_found_i) | (~root_eq_launch_i) | (~(slot_eq_i & ctx_gen_eq_i)));

  // RETIRE: allowed iff full identity (root/launch, ticket, slot, ctx_gen) AND
  // tile/arena/RETIRE_READY-sent metadata all match a live RUNNING ticket.
  assign retire_allow_o =
      msg_valid_i & is_retire_i & exact_match & state_live_i & retire_meta_ok_i;

  // Any non-allowed RETIRE is dropped and hardware-counted with zero live effect.
  assign retire_drop_o = msg_valid_i & is_retire_i & (~retire_allow_o);

  // Guaranteed non-interference output: 1 iff no live ticket state is mutated.
  assign no_live_effect_o = (~cancel_latch_o) & (~cancel_live_ep_o) & (~retire_allow_o);
endmodule
