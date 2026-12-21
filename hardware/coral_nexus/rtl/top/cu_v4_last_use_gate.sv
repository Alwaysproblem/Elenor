// V4-15 (P2-01 · CU-03, CU-08): Pure Verilog-2005 combinational MATRIX_LAST_USE
// trigger and monotonic lockout gate for Coral Nexus CU v4.
//
// Triggers at most once per Task lifetime when:
//   - the verified v4 program table enabled last_use_enable_i,
//   - this Context has not already locked out matrix phases (!already_locked_i),
//   - the final matrix phase has cleanly released (phase_released_i),
//   - its released phase ordinal matches last_use_phase (phase_ordinal_match_i),
//   - every event in last_use_wait_mask has been WAIT-consumed (wait_mask_complete_i),
//   - no post-phase selector is pending (!select_pending_i),
//   - all scalar/vector writebacks are closed (writebacks_closed_i), and
//   - the Task actually held a non-zero matrix pair budget (granted_pairs_nz_i).
//
// Monotonic lockout: lock_next_o and block_matrix_phase_o stay asserted from the
// trigger edge onward (cleared only on reset or new Task entry in cu_tile_issue).
// Zero package dependencies; directly provable by LeanHardware (v2lean + Yosys).
`timescale 1ns/1ps
module cu_v4_last_use_gate (
  input  wire last_use_enable_i,
  input  wire already_locked_i,
  input  wire phase_released_i,
  input  wire phase_ordinal_match_i,
  input  wire wait_mask_complete_i,
  input  wire select_pending_i,
  input  wire writebacks_closed_i,
  input  wire granted_pairs_nz_i,
  output wire trigger_lock_o,
  output wire lock_next_o,
  output wire block_matrix_phase_o
);
  assign trigger_lock_o = last_use_enable_i & (~already_locked_i) &
                          phase_released_i & phase_ordinal_match_i &
                          wait_mask_complete_i & (~select_pending_i) &
                          writebacks_closed_i & granted_pairs_nz_i;

  assign lock_next_o = already_locked_i | trigger_lock_o;
  assign block_matrix_phase_o = already_locked_i | trigger_lock_o;
endmodule
