// V4-12: pure Verilog-2005 combinational independent first_group rotation,
// group-selection mux, fill fault/backpressure, and last-consumer + VMERT
// release leaf. Wired directly inside cu_v4_operand_store and proved by
// LeanHardware (check_leaf.py).
module cu_v4_operand_group_gate (
  input  wire       fill_first_group_i,
  input  wire       fill_slice_lsb_i,
  input  wire [3:0] mac_first_group_i,
  input  wire [3:0] mac_slice_lsb_i,
  input  wire       rs_first_group_i,
  input  wire       rs_slice_lsb_i,
  input  wire [1:0] g_live_i,
  input  wire [1:0] g_same_slice_i,
  input  wire [1:0] g_meta_bad_i,
  input  wire [1:0] g_dup_row_i,
  input  wire [1:0] g_replay_i,
  input  wire [1:0] g_peer_inc_busy_i,
  input  wire       fill_sel_i,
  input  wire       fill_route_bad_i,
  input  wire       fill_cancel_or_flush_i,
  input  wire       fill_owner_ok_i,
  input  wire       fill_struct_ok_i,
  input  wire       stage_valid_i,
  input  wire       stage_dup_row_i,
  input  wire       stage_meta_bad_i,
  input  wire       owner_ok_all_i,
  input  wire [1:0] rel_live_i,
  input  wire [1:0] rel_kill_i,
  input  wire [1:0] rel_last_pending_i,
  input  wire [1:0] rel_final_seen_i,
  input  wire [1:0] rel_other_refs_i,
  output wire       fill_group_o,
  output wire [3:0] mac_group_o,
  output wire       rs_group_o,
  output wire       fill_bad_o,
  output wire       fill_ready_o,
  output wire [1:0] release_o
);
  assign fill_group_o = fill_first_group_i ^ fill_slice_lsb_i;
  assign mac_group_o  = mac_first_group_i ^ mac_slice_lsb_i;
  assign rs_group_o   = rs_first_group_i ^ rs_slice_lsb_i;

  wire sel_live         = fill_group_o ? g_live_i[1]          : g_live_i[0];
  wire sel_same_slice   = fill_group_o ? g_same_slice_i[1]    : g_same_slice_i[0];
  wire sel_meta_bad     = fill_group_o ? g_meta_bad_i[1]      : g_meta_bad_i[0];
  wire sel_dup_row      = fill_group_o ? g_dup_row_i[1]       : g_dup_row_i[0];
  wire sel_replay       = fill_group_o ? g_replay_i[1]        : g_replay_i[0];
  wire sel_peer_inc_bsy = fill_group_o ? g_peer_inc_busy_i[1] : g_peer_inc_busy_i[0];

  assign fill_bad_o = fill_route_bad_i ||
                      (fill_sel_i && !fill_cancel_or_flush_i &&
                       (!fill_owner_ok_i || !fill_struct_ok_i || sel_replay ||
                        sel_meta_bad || sel_dup_row || stage_dup_row_i || stage_meta_bad_i));

  assign fill_ready_o = fill_sel_i && !fill_bad_o && !stage_valid_i && fill_owner_ok_i &&
                        owner_ok_all_i && (sel_live ? sel_same_slice : !sel_peer_inc_bsy);

  assign release_o[0] = rel_live_i[0] && !rel_kill_i[0] && rel_last_pending_i[0] &&
                        rel_final_seen_i[0] && !rel_other_refs_i[0];
  assign release_o[1] = rel_live_i[1] && !rel_kill_i[1] && rel_last_pending_i[1] &&
                        rel_final_seen_i[1] && !rel_other_refs_i[1];
endmodule
