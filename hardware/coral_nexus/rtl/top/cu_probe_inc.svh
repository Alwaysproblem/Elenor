// Verification only: all assignments in this include end at public read-only taps.
// The MFE's segment tag is not the descriptor tag. Use the tracker slot selected by
// each handshake, then the immutable ledger owner. Never use the currently issuing Context.
`include "rvv_backend_define.svh"
`define CU_LED u_cu_issue.u_ledger
`define CU_BACKEND u_core.u_core.rvvCore.rvvCoreWrapper.core.backend
wire cncu_submit /*verilator public_flat*/ = cu_desc_valid && mfe_desc_mux_ready;
wire [31:0] cncu_submit_tag /*verilator public_flat*/ = cu_desc.txn_id;
wire [511:0] cncu_submit_owner /*verilator public_flat*/ = `CU_LED.submit_owner_i;
wire [31:0] cncu_submit_frame /*verilator public_flat*/ = cu_desc.arena_generation;
wire [31:0] cncu_submit_binding /*verilator public_flat*/ = cu_desc.binding_id;
wire [31:0] cncu_submit_bgen /*verilator public_flat*/ = cu_desc.binding_generation;
wire [31:0] cncu_submit_length /*verilator public_flat*/ = cu_desc.bytes;
wire [31:0] cncu_submit_l2 /*verilator public_flat*/ = cu_desc.binding_offset;
wire [31:0] cncu_submit_local /*verilator public_flat*/ = cu_desc.local_offset;
wire cncu_submit_in /*verilator public_flat*/ = cu_desc.src_kind == c032_mfe_pkg::KIND_EXT;
wire cncu_term /*verilator public_flat*/ = mfe_term_fire_w;
wire [31:0] cncu_term_tag /*verilator public_flat*/ = mfe_term.txn_id;
wire [1:0] cncu_term_state /*verilator public_flat*/ = mfe_term.final_state;
wire cncu_publish /*verilator public_flat*/ = cu_comp_valid && u_cu_issue.comp_ready_i;
wire [511:0] cncu_pub_owner /*verilator public_flat*/ = `CU_LED.publish_owner_o;
wire [63:0] cncu_pub_slot /*verilator public_flat*/ = cu_comp.key.local_event_id;
wire [63:0] cncu_pub_inc /*verilator public_flat*/ = cu_comp.key.seq;
// A previously held ledger candidate can be cancelled before W6 accepts it.
wire cncu_pub_ok /*verilator public_flat*/ = cu_comp.status == c033_event_pkg::EV_DONE;
wire cncu_phase_fire /*verilator public_flat*/ = u_cu_issue.signal_phase &&
    u_cu_issue.legacy_pass_o && u_cu_issue.legacy_fire_i;
wire [4:0] cncu_phase_index /*verilator public_flat*/ = u_cu_issue.index;
wire [CONTEXT_COUNT-1:0] cncu_entry /*verilator public_flat*/ = core_entry_start_valid;
`ifdef CN_CU_R5_EXEC
// P1 sample, before the gated launch pulse is registered. CAM and physical
// slot numbering are intentionally different; observe both independently.
wire [1:0] cncu_r5_start /*verilator public_flat*/ = entry_start_gated_w;
wire [1:0] cncu_r5_wait /*verilator public_flat*/ = entry_start_pending_q;
wire [1:0] cncu_r5_live /*verilator public_flat*/ = cu_live;
wire [1:0] cncu_r5_legacy /*verilator public_flat*/ = cu_legacy_eligible;
wire [1:0] cncu_r5_w1 /*verilator public_flat*/ = ep_ctx_accepted;
wire [1:0] cncu_r5_placed /*verilator public_flat*/ = ep_place_valid;
wire [1:0] cncu_r5_ready /*verilator public_flat*/ = is_ready & is_resident;
wire [1:0] cncu_r5_active /*verilator public_flat*/ = cu_active_cam;
wire [1:0] cncu_r5_complete /*verilator public_flat*/ = u_cu_tables.complete;
`ifdef CN_CU_V4_EXEC
wire [1:0] cncu_v4_struct_ok /*verilator public_flat*/ = cu_table_struct_ok;
wire [1:0] cncu_v4_unwired /*verilator public_flat*/ = cu_table_unwired;
wire [1:0] cncu_v4_supported /*verilator public_flat*/ = cu_v4_slot_supported;
`endif
wire [1:0] cncu_r5_slot /*verilator public_flat*/;
wire [1:0] cncu_r5_cam /*verilator public_flat*/;
wire [1:0] cncu_r5_setup /*verilator public_flat*/;
wire [1:0] cncu_r5_identity /*verilator public_flat*/;
wire [1:0] cncu_r5_owner /*verilator public_flat*/;
wire [1:0] cncu_r5_sp /*verilator public_flat*/;
wire [1:0] cncu_r5_size /*verilator public_flat*/;
wire [1:0] cncu_r5_desc /*verilator public_flat*/;
wire cncu_r5_perturb /*verilator public_flat*/ = cu_bad_generation_i && cu_test_value_i==1;
wire [31:0] cncu_r5_pc /*verilator public_flat*/ = cu_helper_pc;
for (genvar c=0;c<CONTEXT_COUNT;c++) begin : g_r5_eligibility_probe
  assign cncu_r5_slot[c] = lc_ctx_program_slot[c*64+:64] == 64'(SLOT_BYTES);
  assign cncu_r5_cam[c] = lc_ctx_slot[c];
`ifdef CN_CU_V4_EXEC
  assign cncu_r5_setup[c] = g_cu_eligible[c].gate.w1_ticket_ready_i &&
                            g_cu_eligible[c].gate.frame_gen_match_i &&
                            g_cu_eligible[c].gate.bindings_sp_ok_i;
`else
  assign cncu_r5_setup[c] = g_cu_eligible[c].gate.task_setup_ready_i;
`endif
  assign cncu_r5_identity[c] = g_cu_eligible[c].gate.slot_identity_match_i;
  wire physical = cncu_r5_slot[c];
  assign cncu_r5_owner[c] = ep_place_ctx_gen[c*64+:64] == ep_ctx_owner[c].ctx.ctx_generation;
  assign cncu_r5_sp[c] = cu_stack_tops[physical][3:0]==0 && cu_stack_tops[physical]<=cu_frame_bytes[physical];
  assign cncu_r5_size[c] = ep_place_reserved[c*64+:64]==64'(cu_frame_bytes[physical]);
  assign cncu_r5_desc[c] = lc_setup_ready[c] && ep_launch_count[c*64+:64]==64'(cu_binding_counts[physical]);
end
wire cncu_r5_mux /*verilator public_flat*/ = mfe_desc_mux_valid && mfe_desc_mux_ready;
wire cncu_r5_mover /*verilator public_flat*/ = mv_desc_valid;
`endif
wire [63:0] cncu_arena [CONTEXT_COUNT] /*verilator public_flat*/;
for (genvar c=0;c<CONTEXT_COUNT;c++) begin : g_cu_probe_placement
  assign cncu_arena[c] = ep_place_arena_gen[c*64+:64];
end
wire cncu_open_phase /*verilator public_flat*/ = |u_cu_issue.grant;
wire cncu_control /*verilator public_flat*/ = cncu_open_phase || |u_cu_issue.consume;
wire [63:0] cncu_grant_id /*verilator public_flat*/ = u_cu_issue.u_group.phase_i[hx_ctx];
`ifdef CN_CU_MULTI
wire [3:0] cncu_first /*verilator public_flat*/ = u_cu_issue.u_group.first;
wire [3:0] cncu_second /*verilator public_flat*/ = u_cu_issue.u_group.second;
wire [63:0] cncu_epoch /*verilator public_flat*/ = u_cu_issue.program_epoch_i[hx_ctx];
wire [3:0] cncu_consume /*verilator public_flat*/ = u_cu_issue.consume[hx_ctx];
wire [63:0] cncu_grant_phase /*verilator public_flat*/ = u_cu_issue.grant_id[hx_ctx];
wire [5:0] cncu_ordinal /*verilator public_flat*/ = u_cu_issue.chain_ordinal_i;
`else
wire cncu_grant_mask /*verilator public_flat*/ = u_cu_issue.u_group.instances_o[hx_ctx];
`endif
wire [63:0] cncu_event /*verilator public_flat*/ = cu_alloc_key.local_event_id;
wire [63:0] cncu_inc /*verilator public_flat*/ = cu_alloc_key.seq;
wire cncu_cancel /*verilator public_flat*/ = cu_cancel_valid;
wire [31:0] cncu_cancel_tag /*verilator public_flat*/ = cu_cancel_txn;
wire [1:0] cncu_ack_status /*verilator public_flat*/ = mfe_tack.final_state;
wire cncu_fault /*verilator public_flat*/ = cu_issue_fault && cu_issue_ready;
wire [31:0] cncu_helper_seq /*verilator public_flat*/ = nx_owner_op_seq;
// A blocked offer is a diagnostic, never an accepted descriptor or a service beat.
wire cncu_order_wait /*verilator public_flat*/ = u_cu_issue.move_offer[hx_ctx] && !u_cu_issue.ordered;

// Indices on a valid handshake are the actual MFE record selectors. The finish
// and bank data beats precede local_rsp; r_txn already drives local_rsp_i.txn_id.
wire cncu_remote_req /*verilator public_flat*/ = u_mfe.mem_fire;
wire cncu_remote_rsp /*verilator public_flat*/ = u_mfe.rsp_fire;
wire cncu_remote_ack /*verilator public_flat*/ = u_mfe.term_ack_fire;
wire cncu_local_req /*verilator public_flat*/ = u_mfe.local_req_fire;
wire cncu_local_rsp /*verilator public_flat*/ = u_mfe.local_rsp_fire;
wire cncu_remote_match /*verilator public_flat*/ = u_mfe.rsp_match;
wire cncu_local_match /*verilator public_flat*/ = u_mfe.local_rsp_match;
wire [31:0] cncu_remote_status /*verilator public_flat*/ = mfe_mem_rsp.status;
wire [3:0] cncu_local_status /*verilator public_flat*/ = mfe_lrsp.status;
wire [31:0] cncu_req_pick /*verilator public_flat*/ = 32'(u_mfe.req_pick);
wire [31:0] cncu_rsp_pick /*verilator public_flat*/ = 32'(u_mfe.rsp_idx);
wire [31:0] cncu_ack_pick /*verilator public_flat*/ = 32'(u_mfe.term_pick);
wire [31:0] cncu_lreq_pick /*verilator public_flat*/ = 32'(u_mfe.lreq_pick);
wire [31:0] cncu_lrsp_pick /*verilator public_flat*/ = 32'(u_mfe.local_rsp_idx);
wire [CONTEXT_COUNT-1:0] cncu_bank_write /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_bank_read /*verilator public_flat*/;
for (genvar c=0;c<CONTEXT_COUNT;c++) begin : g_cu_probe_bank
  assign cncu_bank_write[c] = u_mfeport.spm_req_o[c].wvalid && u_mfeport.spm_rsp_i[c].wready;
  assign cncu_bank_read[c] = u_mfeport.spm_req_o[c].rready && u_mfeport.spm_rsp_i[c].rvalid;
end
wire [31:0] cncu_parent [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_wire [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_slot [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_generation [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_frame [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_binding [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_bgen [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_length [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_l2 [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_local [MFE_INFLIGHT] /*verilator public_flat*/;
wire [MFE_INFLIGHT-1:0] cncu_in /*verilator public_flat*/;
for (genvar r=0;r<MFE_INFLIGHT;r++) begin : g_cu_probe_record
  assign cncu_parent[r]=u_mfe.u_tracker.etxn[r];
  assign cncu_wire[r]=u_mfe.r_wtxn[r];
  assign cncu_slot[r]=u_mfe.r_ctx[r];
  assign cncu_generation[r]=u_mfe.r_cgen[r];
  assign cncu_frame[r]=u_mfe.r_arena[r];
  assign cncu_binding[r]=u_mfe.r_bid[r];
  assign cncu_bgen[r]=u_mfe.r_bgen[r];
  assign cncu_length[r]=u_mfe.r_seglen[r];
  assign cncu_l2[r]=u_mfe.r_boff[r]+u_mfe.r_moved[r];
  assign cncu_local[r]=u_mfe.r_local[r]+u_mfe.r_moved[r];
  assign cncu_in[r]=u_mfe.r_dir_in[r];
end

// A previously issued vector read is closed on the real owner-matched bank
// response, not on the presentation of a new DBus request or its retirement.
wire cncu_vec_start /*verilator public_flat*/ = u_vec_bridge.launch_fire;
wire cncu_vec_store_injected /*verilator public_flat*/ = cu_hold_req && |cu_bridge_valid;
`ifdef CN_CU_R5_EXEC
// B_LAUNCH owns the payload. Distinguish the production interval gate from
// test backpressure, including an offer blocked by both on the same edge.
wire cncu_vec_interlock /*verilator public_flat*/ =
    cu_store_valid[u_vec_bridge.cur][1] && cu_store_hold[u_vec_bridge.cur][1];
wire [31:0] cncu_vec_wmask /*verilator public_flat*/ = vec_req[u_vec_bridge.cur].wmask;
wire cncu_store_blocked = cncu_vec_store_injected || cncu_vec_interlock;
`else
wire cncu_store_blocked = cncu_vec_store_injected;
`endif
`ifdef CN_CU_MULTI
// Observe W4 before the withholding gates. A waiting bridge alone is not a
// held response: the selected producer must actually be offering a beat.
wire cncu_vec_rsp /*verilator public_flat*/ = |(vec_rsp_valid & vec_rsp_ready);
wire cncu_vec_blocked /*verilator public_flat*/ =
    cncu_store_blocked || |(cu_bridge_ready & vec_rsp_valid & ~vec_rsp_ready);
wire cncu_vec_injected /*verilator public_flat*/ = cu_hold_rsp;
wire [31:0] cncu_vec_mask /*verilator public_flat*/ = vec_rsp[u_vec_bridge.cur].bmask;
wire [31:0] cncu_vec_data [8] /*verilator public_flat*/;
for (genvar w=0;w<8;w++) begin : g_cu_probe_vector
  assign cncu_vec_data[w] = vec_rsp[u_vec_bridge.cur].data[32*w+:32];
end
wire cncu_half_wait /*verilator public_flat*/ = cu_input_offer && !cu_input_allow;
wire cncu_half_release /*verilator public_flat*/ = u_cu_ingress.half_release;
`else
wire cncu_vec_rsp /*verilator public_flat*/ = u_vec_bridge.resp_fire;
wire cncu_vec_blocked /*verilator public_flat*/ =
    cncu_store_blocked || (cu_hold_rsp && |cu_bridge_ready);
`ifdef CN_CU_R5_EXEC
// The aligned DBus address alone cannot distinguish adjacent input and scratch bytes.
wire [31:0] cncu_vec_mask /*verilator public_flat*/ = vec_rsp[u_vec_bridge.cur].bmask;
`endif
`endif
wire cncu_vec_match /*verilator public_flat*/ =
    u_vec_bridge.vec_rsp_i[u_vec_bridge.cur].owner == u_vec_bridge.cur_owner;
wire [1:0] cncu_vec_state /*verilator public_flat*/ = u_vec_bridge.vec_rsp_i[u_vec_bridge.cur].final_state;
wire cncu_vec_write /*verilator public_flat*/ = u_vec_bridge.cur_write;
wire [7:0] cncu_vec_subop /*verilator public_flat*/ = u_vec_bridge.cur_owner.subop_id;
wire [31:0] cncu_vec_seq /*verilator public_flat*/ = u_vec_bridge.cur_owner.owner_op_seq;
wire [31:0] cncu_vec_addr /*verilator public_flat*/ = u_vec_bridge.cur_addr;
wire [31:0] cncu_vec_size /*verilator public_flat*/ = 32'(u_vec_bridge.cur_size);
wire [31:0] cncu_vec_slot /*verilator public_flat*/ = u_vec_bridge.cur_owner.ctx_slot;
wire [15:0] cncu_vec_gen /*verilator public_flat*/ = u_vec_bridge.cur_owner.ctx_generation;

`ifdef CN_CU_MULTI
// A parked WAIT can succeed while another Context owns the helper head.
wire [CONTEXT_COUNT-1:0] cncu_wait_success /*verilator public_flat*/ = u_cu_issue.wait_success & cu_stream;
wire [63:0] cncu_wait_ctx [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_wait_gen [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_wait_slot [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_wait_inc [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_wait_frame [CONTEXT_COUNT] /*verilator public_flat*/;
for (genvar c=0;c<CONTEXT_COUNT;c++) begin : g_cu_probe_wait
  assign cncu_wait_ctx[c] = u_cu_issue.release_key[c].ctx.ctx_slot;
  assign cncu_wait_gen[c] = u_cu_issue.release_key[c].ctx.ctx_generation;
  assign cncu_wait_slot[c] = u_cu_issue.release_key[c].local_event_id;
  assign cncu_wait_inc[c] = u_cu_issue.release_key[c].seq;
  assign cncu_wait_frame[c] = u_cu_issue.release_key[c].event_generation;
end
wire [RV_RET_LANES-1:0] cncu_rv_done /*verilator public_flat*/ = rv_ret_valid & rv_ret_vtmv;
wire [RV_RET_LANES-1:0] cncu_stop /*verilator public_flat*/;
wire cncu_rv_ctx [RV_RET_LANES] /*verilator public_flat*/;
wire [15:0] cncu_rv_gen [RV_RET_LANES] /*verilator public_flat*/;
wire [31:0] cncu_rv_seq [RV_RET_LANES] /*verilator public_flat*/;
for (genvar r=0;r<RV_RET_LANES;r++) begin : g_cu_probe_vtmv
  // The Core's taskRetRetired is sticky. Match the saved STOP owner to
  // the real retirement beat, not the earlier CSR fire or a later drain.
  localparam int C = r / RETIRE_LANES;
  assign cncu_stop[r] = core_task_stop_valid[C] && rt_owner_valid[r] &&
      rt_owner_gen[r*16+:16] == ts_owner_gen_flat[C*16+:16] &&
      rt_owner_seq[r*32+:32] == ts_owner_seq_flat[C*32+:32] &&
      rt_owner_subop[r*8+:8] == ts_owner_subop_flat[C*8+:8];
  assign cncu_rv_ctx[r] = rv_ret_ctx[r];
  assign cncu_rv_gen[r] = rv_ret_gen[r];
  assign cncu_rv_seq[r] = rv_ret_seq[r];
end
`endif

// Use the accepted E2 lane and the independently observed mode-check lane. A
// malformed route (including zero) must remain visible even if no RS sees it.
wire [VME_N-1:0] cncu_e2 /*verilator public_flat*/ = vme_e2_valid & vme_e2_is_tile;
wire [VME_N-1:0] cncu_mode /*verilator public_flat*/;
wire [63:0] cncu_e2_tag [VME_N] /*verilator public_flat*/;
wire [31:0] cncu_e2_pc [VME_N] /*verilator public_flat*/;
wire [3:0] cncu_e2_class [VME_N] /*verilator public_flat*/;
wire cncu_e2_ctx [VME_N] /*verilator public_flat*/;
// Physical routing is a multi-instance observation only.
`ifdef CN_CU_MULTI
wire [3:0] cncu_e2_route [VME_N] /*verilator public_flat*/;
wire [4:0] cncu_e2_select [VME_N] /*verilator public_flat*/;
wire cncu_e2_group [VME_N] /*verilator public_flat*/;
wire cncu_e2_armed [VME_N] /*verilator public_flat*/;
wire cncu_e2_bank [VME_N] /*verilator public_flat*/;
wire [31:0] cncu_e2_txn [VME_N] /*verilator public_flat*/;
`endif
wire [63:0] cncu_mode_tag [VME_N] /*verilator public_flat*/;
wire [31:0] cncu_mode_pc [VME_N] /*verilator public_flat*/;
wire [3:0] cncu_mode_class [VME_N] /*verilator public_flat*/;
wire cncu_mode_ctx [VME_N] /*verilator public_flat*/;
wire [3:0] cncu_mode_mt [VME_N] /*verilator public_flat*/;
wire [31:0] cncu_mtype [VME_N] /*verilator public_flat*/;
wire [31:0] cncu_vtype [VME_N] /*verilator public_flat*/;
wire [31:0] cncu_drain_row [VME_N] /*verilator public_flat*/;
wire [VME_N-1:0] cncu_mode_ok /*verilator public_flat*/ = vs_fire & ~vme_mode_reject;
`ifndef CN_CU_MULTI
// T043-N: the Core's settled VL per lane as exported on the wrapper port, the
// same observation for both N1 providers. R5 also receives it as cu_r5_vl; the
// original N1 leaves the port open, so read the port itself like the C041 probe.
wire [7:0] cncu_mode_vl [VME_N] /*verilator public_flat*/;
`endif
for (genvar l=0;l<VME_N;l++) begin : g_cu_probe_lane
  wire c = vme_e2_ctx[l];
  assign cncu_e2_tag[l] = vme_e2_tag_flat[64*l+:64];
  assign cncu_e2_pc[l] = cu_phy_e2_pc[32*l+:32];
  assign cncu_e2_class[l] = vme_e2_op_class[l];
  assign cncu_e2_ctx[l] = c;
`ifdef CN_CU_MULTI
  assign cncu_e2_route[l] = cu_phy_route[4*c+:4];
  assign cncu_e2_select[l] = cu_selected_row[c];
  assign cncu_e2_group[l] = cu_selected_group[c];
  assign cncu_e2_armed[l] = cu_pending[c];
  assign cncu_e2_bank[l] = cu_phy_bank[c];
  assign cncu_e2_txn[l] = cu_phy_txn[c];
`endif
  assign cncu_mode[l] = vs_valid[l] && (vs_op_class[4*l+:4] inside {[4'd4:4'd8]});
  assign cncu_mode_class[l] = vs_op_class[4*l+:4];
  assign cncu_mode_tag[l] = vs_robtag[l];
  assign cncu_mode_pc[l] = vs_pc[32*l+:32];
  assign cncu_mode_ctx[l] = vs_ctx[l];
  assign cncu_mode_mt[l] = vs_tile_idx[4*l+:4];
  assign cncu_mtype[l] = vs_mtype[32*l+:32];
  assign cncu_vtype[l] = vs_vtype[32*l+:32];
  assign cncu_drain_row[l] = cu_phy_drain_row[32*l+:32];
`ifndef CN_CU_MULTI
  assign cncu_mode_vl[l] = u_core.io_ctx_vmeSettleStateVl_flat[8*l+:8];
`endif
end

`ifdef CN_CU_MULTI
// Grant->chain state and releases are per owner, not the scalar helper head.
wire [CONTEXT_COUNT-1:0] cncu_active /*verilator public_flat*/ = u_cu_issue.active;
wire [CONTEXT_COUNT-1:0] cncu_phase_release /*verilator public_flat*/ = u_cu_issue.phase_release;
wire [CONTEXT_COUNT-1:0] cncu_settled /*verilator public_flat*/ = u_cu_issue.engine_closed_i;
wire [511:0] cncu_lease_owner [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_lease_gen [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_phase_ack /*verilator public_flat*/ = u_cu_issue.phase_ack;
wire cncu_bank_release /*verilator public_flat*/ = cu_release_valid;
wire [31:0] cncu_release_txn /*verilator public_flat*/ = cu_release_txn;
wire [63:0] cncu_phase [CONTEXT_COUNT] /*verilator public_flat*/;
wire [3:0] cncu_map [2*CONTEXT_COUNT] /*verilator public_flat*/;
// The grant is per logical slot. Its two independently reusable bank routes
// remain observable even after END and (until recycled) after publication.
wire [3:0] cncu_route [4*CONTEXT_COUNT] /*verilator public_flat*/;
wire [5:0] cncu_chain [4*CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_chain_tag [4*CONTEXT_COUNT] /*verilator public_flat*/;
wire cncu_am_bank [4*CONTEXT_COUNT] /*verilator public_flat*/;
wire cncu_end [4*CONTEXT_COUNT] /*verilator public_flat*/;
wire cncu_abort_chain [4*CONTEXT_COUNT] /*verilator public_flat*/;
wire cncu_closing [4*CONTEXT_COUNT] /*verilator public_flat*/;
wire cncu_published [4*CONTEXT_COUNT] /*verilator public_flat*/;
wire cncu_ack [4*CONTEXT_COUNT] /*verilator public_flat*/;
for (genvar c=0;c<CONTEXT_COUNT;c++) begin : g_cu_probe_phase
  assign cncu_lease_owner[c] = u_cu_issue.grant_owner[c];
  assign cncu_lease_gen[c] = u_cu_issue.grant_owner[c].ctx.ctx_generation;
  assign cncu_phase[c] = u_cu_issue.grant_id[c];
  for (genvar s=0;s<2;s++) begin : g_slot
    assign cncu_map[2*c+s] = 4'(u_cu_issue.mapping[c][s]);
    for (genvar b=0;b<2;b++) begin : g_bank
      localparam int S = 2*b+s;
      localparam int I = 4*c+S;
      assign cncu_route[I] = 4'(u_cu_issue.routes[c][S]);
      assign cncu_chain[I] = u_cu_issue.chain_numbers[c][S];
      assign cncu_chain_tag[I] = u_cu_issue.chain_tags[c][S];
      assign cncu_am_bank[I] = u_cu_issue.chain_banks[c][S];
      assign cncu_end[I] = u_cu_issue.chain_end[c][S];
      assign cncu_abort_chain[I] = u_cu_issue.abort_chain[c][S];
      assign cncu_closing[I] = u_cu_issue.chain_closing[c][S];
      assign cncu_published[I] = u_cu_issue.chain_published[c][S];
      assign cncu_ack[I] = u_cu_issue.terminal_ack[c][S];
    end
  end
end

// Observe reservation, source offer, transfer and sticky application on
// their own buses. The accepted txn lives in the selected ledger record;
// neither the current descriptor nor a helper-head slot identifies it.
localparam int CU_KEY_W = $bits(c033_event_pkg::event_key_t);
wire cncu_alloc /*verilator public_flat*/ = u_events.alloc_fire;
wire [31:0] cncu_alloc_tag /*verilator public_flat*/ = `CU_LED.txn_o;
wire [CU_KEY_W-1:0] cncu_alloc_key /*verilator public_flat*/ = u_events.alloc_key_i;
wire [63:0] cncu_alloc_prod /*verilator public_flat*/ = u_events.alloc_producer_i;
wire [1:0] cncu_alloc_kind /*verilator public_flat*/ = u_events.alloc_kind_i;
wire cncu_offer /*verilator public_flat*/ = cu_comp_valid;
wire [CU_KEY_W-1:0] cncu_offer_key /*verilator public_flat*/ = cu_comp.key;
wire [63:0] cncu_offer_prod /*verilator public_flat*/ = cu_comp.producer_id;
wire [2:0] cncu_offer_status /*verilator public_flat*/ = cu_comp.status;
wire [63:0] cncu_offer_error /*verilator public_flat*/ = cu_comp.error_code;
wire cncu_pub_selected /*verilator public_flat*/ = `CU_LED.pr >= 0;
wire [31:0] cncu_pub_tag /*verilator public_flat*/ =
    cncu_pub_selected ? `CU_LED.tag[`CU_LED.pr] : '0;
wire cncu_tx /*verilator public_flat*/ = u_events.comp_valid_i[0] && u_events.comp_ready_o[0];
wire cncu_stored /*verilator public_flat*/ = cu_comp_stored;
wire cncu_refused /*verilator public_flat*/ = cu_comp_refused;
wire cncu_collision /*verilator public_flat*/ = cu_comp_collision;
wire cncu_w6_fire /*verilator public_flat*/ = u_events.comp_fire;
wire [EV_SOURCES-1:0] cncu_w6_source /*verilator public_flat*/ = u_events.comp_ready_o;
wire [CU_KEY_W-1:0] cncu_w6_key /*verilator public_flat*/ = u_events.comp_g.key;
wire [63:0] cncu_w6_prod /*verilator public_flat*/ = u_events.comp_g.producer_id;
wire [2:0] cncu_w6_status /*verilator public_flat*/ = u_events.comp_g.status;
wire [63:0] cncu_w6_error /*verilator public_flat*/ = u_events.comp_g.error_code;
wire cncu_w6_apply /*verilator public_flat*/ = u_events.comp_apply;
wire cncu_wait /*verilator public_flat*/ = u_cu_issue.wait_taken;
wire [CU_KEY_W-1:0] cncu_wait_key /*verilator public_flat*/ = u_events.wait_keys_i[0];
wire cncu_wait_park /*verilator public_flat*/ = ev_wait_park;
wire cncu_wait_ok /*verilator public_flat*/ = ev_wait_dok;
wire cncu_wait_fail /*verilator public_flat*/ = ev_wait_dfail;
wire [CONTEXT_COUNT-1:0] cncu_wait_release /*verilator public_flat*/ = u_cu_issue.release_valid;
wire [CONTEXT_COUNT-1:0] cncu_wait_release_ok /*verilator public_flat*/ = u_cu_issue.wait_success;
wire [CU_KEY_W-1:0] cncu_release_key [CONTEXT_COUNT] /*verilator public_flat*/;

// Keep the registered tracker receipts in their observed cycle. A reject
// can clear an accepted parent without producing VMERT or RVV retirement.
`define CU_TRACK u_vme_engine.u_settle
wire cncu_tracker_fault /*verilator public_flat*/ = `CU_TRACK.fault_o;
wire [VME_N-1:0] cncu_reject /*verilator public_flat*/ = `CU_TRACK.reject_valid_i;
wire cncu_reject_ctx [VME_N] /*verilator public_flat*/;
wire [15:0] cncu_reject_gen [VME_N] /*verilator public_flat*/;
wire [63:0] cncu_reject_tag [VME_N] /*verilator public_flat*/;
for (genvar l=0;l<VME_N;l++) begin : g_cu_probe_reject
  assign cncu_reject_ctx[l] = `CU_TRACK.reject_ctx_i[l];
  assign cncu_reject_gen[l] = `CU_TRACK.reject_gen_i[l];
  assign cncu_reject_tag[l] = `CU_TRACK.reject_tag_i[l];
end
wire [CONTEXT_COUNT-1:0] cncu_isolate /*verilator public_flat*/ = cu_isolate_fire;
wire [63:0] cncu_isolate_tag [CONTEXT_COUNT] /*verilator public_flat*/;
wire [7:0] cncu_matrix_count [CONTEXT_COUNT] /*verilator public_flat*/;
wire [2:0] cncu_settle_count [CONTEXT_COUNT] /*verilator public_flat*/;
wire [4:0] cncu_late_delta [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_late_count [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_ticket_gen [CONTEXT_COUNT] /*verilator public_flat*/;
wire [15:0] cncu_core_gen [CONTEXT_COUNT] /*verilator public_flat*/;
wire [8:0] cncu_close_busy [CONTEXT_COUNT] /*verilator public_flat*/;
wire [30:0] cncu_close_flags [CONTEXT_COUNT] /*verilator public_flat*/;
for (genvar c=0;c<CONTEXT_COUNT;c++) begin : g_cu_probe_closure
  `define CU_GATE g_cu_eligible[c].u_close
  assign cncu_release_key[c] = u_cu_issue.release_key[c];
  assign cncu_ticket_gen[c] = ep_ctx_owner[c].ctx.ctx_generation;
  assign cncu_core_gen[c] = core_per_ctx_gen[c*16+:16];
  assign cncu_matrix_count[c] = cu_matrix_count[c];
  assign cncu_settle_count[c] = `CU_TRACK.settle_count_o[c];
  assign cncu_late_delta[c] = cu_late_delta[c];
  assign cncu_late_count[c] = cu_late_count[c];
  assign cncu_isolate_tag[c] = cu_isolate_tag[c];
  // Sample gate inputs even when entry authorization was already revoked.
  assign cncu_close_busy[c] = {`CU_GATE.endpoint_busy_i, `CU_GATE.backend_busy_i,
      `CU_GATE.w6_busy_i, `CU_GATE.ledger_busy_i, `CU_GATE.operand_busy_i,
      `CU_GATE.engine_busy_i, `CU_GATE.vec_busy_i, `CU_GATE.lsu_busy_i, `CU_GATE.mfe_busy_i};
  assign cncu_close_flags[c][3:0] = {cu_reuse_ok[c], cu_finish_ok[c], cu_drained[c], cu_late_closed[c]};
  assign cncu_close_flags[c][7:4] = {core_advance_gen[c], ep_ctx_accepted[c], ep_ctx_cancelled[c], cu_fail_stop[c]};
  assign cncu_close_flags[c][11:8] = {core_backend_drained[c], w4_closed[c], final_store_visible_q[c], cu_stop_seen[c]};
  assign cncu_close_flags[c][15:12] = {u_cu_issue.pending_park[c], u_endpoint.ts_aborted[c],
      u_endpoint.ts_active[c], cu_live[c]};
  assign cncu_close_flags[c][19:16] = {u_cu_issue.phase_failed[c], ev_wake_fail[c], ev_wake_ok[c], ev_armed[c]};
  assign cncu_close_flags[c][23:20] = {u_cu_issue.cancelling[c], `CU_TRACK.overflow_o[c],
      `CU_TRACK.stale_completion_o[c], `CU_TRACK.isolate_i[c]};
  assign cncu_close_flags[c][27:24] = {core_exec_drained[c], u_cu_issue.operands_closed_i[c],
      u_cu_issue.engine_closed_i[c], u_cu_issue.end_drain_i[c]};
  assign cncu_close_flags[c][30:28] = {cu_scalar_isolate[c], cu_lsu_quiet[c], cu_vector_quiet[c]};
  `undef CU_GATE
end
`undef CU_TRACK

// The endpoint's terminal emitter is acknowledged at the external link,
// not at enqueue. Its ticket stays reserved through the later ledger ACK.
`define CU_TS u_endpoint.terminals
wire cncu_task_start /*verilator public_flat*/ = `CU_TS.acc_start;
wire cncu_task_drain /*verilator public_flat*/ = `CU_TS.acc_drain;
wire cncu_task_retire /*verilator public_flat*/ = `CU_TS.acc_retire;
wire cncu_task_finish /*verilator public_flat*/ = `CU_TS.acc_finish;
wire [63:0] cncu_task_seq /*verilator public_flat*/ = `CU_TS.drain_evidence_seq_i;
wire cncu_task_reclaimed /*verilator public_flat*/ = `CU_TS.local_reclaimed_i;
wire cncu_task_w4 /*verilator public_flat*/ = `CU_TS.w4_closed_i;
// Only the first abort writes status/ref. A later matching cancel can hit
// the same live record, but cannot change the failure selected by FINISH.
wire cncu_task_abort /*verilator public_flat*/ = `CU_TS.abort_hit && !`CU_TS.aborted_o[`CU_TS.sel_abort];
wire [511:0] cncu_abort_owner /*verilator public_flat*/ = `CU_TS.abort_owner_i;
wire [1:0] cncu_abort_status /*verilator public_flat*/ = `CU_TS.abort_status_i;
wire [63:0] cncu_abort_ref /*verilator public_flat*/ = `CU_TS.abort_ref_i;
wire cncu_task_msg /*verilator public_flat*/ = `CU_TS.msg_valid_o;
wire cncu_msg_ready /*verilator public_flat*/ = `CU_TS.msg_ready_i;
wire [511:0] cncu_msg_owner /*verilator public_flat*/ = `CU_TS.msg_o.owner;
wire cncu_msg_completion /*verilator public_flat*/ = `CU_TS.msg_o.is_completion;
wire [1:0] cncu_msg_status /*verilator public_flat*/ = `CU_TS.msg_o.status;
wire [63:0] cncu_msg_ref /*verilator public_flat*/ = `CU_TS.msg_o.first_fault_ref;
wire [63:0] cncu_msg_seq /*verilator public_flat*/ = `CU_TS.msg_o.drain_evidence_seq;
`undef CU_TS
wire cncu_retired /*verilator public_flat*/ = ep_ctx_retired;
wire [63:0] cncu_retired_slot /*verilator public_flat*/ = ep_retired_slot;
wire [63:0] cncu_retired_gen /*verilator public_flat*/ = ep_retired_generation;
wire [63:0] cncu_retired_frame /*verilator public_flat*/ = ep_retired_arena;
wire cncu_task_clear /*verilator public_flat*/ = u_endpoint.reply_fire &&
    u_endpoint.lc_op == c040_endpoint_pkg::L_COMPLETION_ACK && u_endpoint.lg_rsp_code == c040_endpoint_pkg::L_OK;
wire [CTX_AW-1:0] cncu_clear_ctx /*verilator public_flat*/ = u_endpoint.lg_rsp_ctx;

localparam int CU_PROBE_N = `CN_CU_INSTANCES;
wire [3:0] cncu_busy /*verilator public_flat*/ = cu_phy_busy;
wire [3:0] cncu_commit /*verilator public_flat*/ = cu_phy_commit_valid;
wire [15:0] cncu_flags /*verilator public_flat*/ = cu_phy_flag_valid;
wire [63:0] cncu_commit_tag [CU_PROBE_N] /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_settle /*verilator public_flat*/;
wire [63:0] cncu_settle_tag [CU_PROBE_N] /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_vmert /*verilator public_flat*/;
wire [63:0] cncu_vmert_tag [CU_PROBE_N] /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_retire /*verilator public_flat*/;
wire [63:0] cncu_retire_tag [CU_PROBE_N] /*verilator public_flat*/;
wire [1:0] cncu_bank_live [CU_PROBE_N] /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_fill_fire /*verilator public_flat*/;
wire cncu_fill_ctx [CU_PROBE_N] /*verilator public_flat*/;
wire [15:0] cncu_fill_gen [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_fill_phase [CU_PROBE_N] /*verilator public_flat*/;
wire [5:0] cncu_fill_block [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_fill_group [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_fill_txn [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_fill_side [CU_PROBE_N] /*verilator public_flat*/;
wire [4:0] cncu_fill_row [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_fill_seq [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_fill_data [CU_PROBE_N][8] /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_write_fire /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_l_fire /*verilator public_flat*/;
wire [31:0] cncu_l_bytes [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_l_ctx [CU_PROBE_N] /*verilator public_flat*/;
wire [15:0] cncu_l_gen [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_l_phase [CU_PROBE_N] /*verilator public_flat*/;
wire [5:0] cncu_l_block [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_l_group [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_l_txn [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_l_side [CU_PROBE_N] /*verilator public_flat*/;
wire [4:0] cncu_l_row [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_l_seq [CU_PROBE_N] /*verilator public_flat*/;
wire [2:0] cncu_l_word [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_l_data [CU_PROBE_N] /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_operand_wait /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_operand_hold /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_operand_consume /*verilator public_flat*/;
wire cncu_mac_ctx [CU_PROBE_N] /*verilator public_flat*/;
wire [15:0] cncu_mac_gen [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_mac_phase [CU_PROBE_N] /*verilator public_flat*/;
wire [5:0] cncu_mac_block [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_mac_group [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_mac_tag [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_mac_txn [CU_PROBE_N] /*verilator public_flat*/;
`ifdef CN_CU_R5_EXEC
wire [4:0] cncu_mac_step [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_fill_incarnation [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_fill_slice [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_fill_slot [CU_PROBE_N] /*verilator public_flat*/;
wire [5:0] cncu_fill_rows [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_l_incarnation [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_l_slice [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_l_slot [CU_PROBE_N] /*verilator public_flat*/;
wire [5:0] cncu_l_rows [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_mac_incarnation [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_mac_slice [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_mac_slot [CU_PROBE_N] /*verilator public_flat*/;
wire [5:0] cncu_mac_rows [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_group_incarnation [CU_PROBE_N][2] /*verilator public_flat*/;
wire [31:0] cncu_group_slice [CU_PROBE_N][2] /*verilator public_flat*/;
wire cncu_group_slot [CU_PROBE_N][2] /*verilator public_flat*/;
wire [5:0] cncu_group_rows [CU_PROBE_N][2] /*verilator public_flat*/;
wire [31:0] cncu_group_generation [CU_PROBE_N][2] /*verilator public_flat*/;
wire cncu_group_live [CU_PROBE_N][2] /*verilator public_flat*/;
`else
wire [3:0] cncu_mac_step [CU_PROBE_N] /*verilator public_flat*/;
`endif
wire [31:0] cncu_mac_a [CU_PROBE_N][`TE] /*verilator public_flat*/;
wire [31:0] cncu_mac_b [CU_PROBE_N][`TE] /*verilator public_flat*/;
wire [31:0] cncu_vrf_a [CU_PROBE_N][`TE] /*verilator public_flat*/;
wire [31:0] cncu_vrf_b [CU_PROBE_N][`TE] /*verilator public_flat*/;
wire [1:0] cncu_operand_release [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_group_ctx [CU_PROBE_N][2] /*verilator public_flat*/;
wire [15:0] cncu_group_gen [CU_PROBE_N][2] /*verilator public_flat*/;
wire [63:0] cncu_group_phase [CU_PROBE_N][2] /*verilator public_flat*/;
wire [5:0] cncu_group_block [CU_PROBE_N][2] /*verilator public_flat*/;
wire [31:0] cncu_group_a_txn [CU_PROBE_N][2] /*verilator public_flat*/;
wire [31:0] cncu_group_b_txn [CU_PROBE_N][2] /*verilator public_flat*/;
wire [63:0] cncu_group_tag [CU_PROBE_N][2] /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_d_valid /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_d_ready /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_d_fire /*verilator public_flat*/;
wire [31:0] cncu_d_txn [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_d_bank [CU_PROBE_N] /*verilator public_flat*/;
wire [3:0] cncu_d_row [CU_PROBE_N] /*verilator public_flat*/;
wire [3:0] cncu_d_col [CU_PROBE_N] /*verilator public_flat*/;
wire [7:0] cncu_d_beat [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_d_data [CU_PROBE_N] /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_drain_valid /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_drain_ready /*verilator public_flat*/;
wire [63:0] cncu_drain_tag [CU_PROBE_N] /*verilator public_flat*/;
wire [7:0] cncu_drain_child [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_drain_last [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_drain_write [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_drain_data [CU_PROBE_N][4] /*verilator public_flat*/;
wire [31:0] cncu_drain_key [CU_PROBE_N] /*verilator public_flat*/;
wire [CU_PROBE_N-1:0] cncu_writeback /*verilator public_flat*/;
wire [63:0] cncu_writeback_tag [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_writeback_key [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_writeback_write [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_writeback_data [CU_PROBE_N][4] /*verilator public_flat*/;
wire [`NUM_DP_UOP-1:0] cncu_push [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_push_tag [`NUM_DP_UOP] /*verilator public_flat*/;
wire [7:0] cncu_push_child [`NUM_DP_UOP] /*verilator public_flat*/;
wire [`ZVT_LMUL-1:0] cncu_pop [CU_PROBE_N] /*verilator public_flat*/;
wire cncu_pop_bank [CU_PROBE_N] /*verilator public_flat*/;
wire [31:0] cncu_pop_txn [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_pop_tag [CU_PROBE_N][`ZVT_LMUL] /*verilator public_flat*/;
wire [7:0] cncu_pop_child [CU_PROBE_N][`ZVT_LMUL] /*verilator public_flat*/;
wire [7:0] cncu_pop_vl [CU_PROBE_N][`ZVT_LMUL] /*verilator public_flat*/;
wire [7:0] cncu_pop_row [CU_PROBE_N][`ZVT_LMUL] /*verilator public_flat*/;
wire [31:0] cncu_pop_key [CU_PROBE_N][`ZVT_LMUL] /*verilator public_flat*/;
wire [63:0] cncu_flags_tag [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire [4:0] cncu_flags_bits [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire [`NUM_BLK-1:0] cncu_fpexp [CU_PROBE_N] /*verilator public_flat*/;
wire [63:0] cncu_fpexp_tag [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire cncu_fpexp_owner [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire [4:0] cncu_fpexp_bits [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire [63:0] cncu_pe_tag [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire [63:0] cncu_pe_mask [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_lanes [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_strip [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_mt [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire cncu_pe_stream [CU_PROBE_N][`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_a [CU_PROBE_N][`NUM_BLK][`TE/2*`COMPRATIO] /*verilator public_flat*/;
wire [31:0] cncu_pe_b [CU_PROBE_N][`NUM_BLK][`TE/2] /*verilator public_flat*/;
for (genvar k=0;k<`NUM_DP_UOP;k++) begin : g_cu_probe_dispatch
  assign cncu_push_tag[k] = `CU_BACKEND.rs_dp2zvt[k].rob_tag;
  assign cncu_push_child[k] = 8'(`CU_BACKEND.rs_dp2zvt[k].uop_index);
end
for (genvar p=0;p<CU_PROBE_N;p++) begin : g_cu_probe_instance
  `define CU_ZVT `CU_BACKEND.g_cu_zvt[p]
  `define CU_VME `CU_ZVT.vme
  `define CU_OP `CU_ZVT.u_operands
  // The W3 receiver accepts a line; the RAM writes individual words on
  // later edges. Keep the physical write enable independent of L reporting.
  assign cncu_fill_fire[p] = `CU_OP.fill_fire;
  assign cncu_fill_ctx[p] = `CU_OP.fill_ctx_i;
  assign cncu_fill_gen[p] = `CU_OP.fill_gen_i;
  assign cncu_fill_phase[p] = `CU_OP.fill_phase_i;
  assign cncu_fill_block[p] = `CU_OP.fill_block_i;
  assign cncu_fill_group[p] = `CU_OP.fill_group_i;
  assign cncu_fill_txn[p] = `CU_OP.fill_txn_i;
  assign cncu_fill_side[p] = `CU_OP.fill_side_i;
  assign cncu_fill_row[p] = `CU_OP.fill_row_i;
  assign cncu_fill_seq[p] = `CU_OP.fill_seq_i;
  for (genvar w=0;w<8;w++) begin : g_fill_word
    assign cncu_fill_data[p][w] = `CU_OP.fill_data_i[32*w+:32];
  end
  assign cncu_write_fire[p] = `CU_OP.write_fire;
  assign cncu_l_fire[p] = `CU_OP.l_fire;
`ifdef CN_CU_R5_EXEC
  assign cncu_l_bytes[p] = 32'(`CU_OP.l_bytes);
  // A new fill can coincide with the last word of a different staged row.
  assign cncu_fill_incarnation[p] = `CU_OP.supply_i.fill.fragment.incarnation;
  assign cncu_fill_slice[p] = `CU_OP.supply_i.fill.fragment.slice_index;
  assign cncu_fill_slot[p] = `CU_OP.supply_i.fill.fragment.slot;
  assign cncu_fill_rows[p] = `CU_OP.supply_i.fill.fragment.rows;
  assign cncu_l_incarnation[p] = `CU_OP.l_frag_q.incarnation;
  assign cncu_l_slice[p] = `CU_OP.l_frag_q.slice_index;
  assign cncu_l_slot[p] = `CU_OP.l_frag_q.slot;
  assign cncu_l_rows[p] = `CU_OP.l_frag_q.rows;
  assign cncu_mac_incarnation[p] = `CU_OP.rs_rec.fragment.incarnation;
  assign cncu_mac_slice[p] = `CU_OP.rs_rec.fragment.slice_index;
  assign cncu_mac_slot[p] = `CU_OP.rs_rec.fragment.slot;
  assign cncu_mac_rows[p] = `CU_OP.rs_rec.fragment.rows;
`else
  assign cncu_l_bytes[p] = $bits(`CU_OP.l_data)/`BYTE_WIDTH;
`endif
  assign cncu_l_ctx[p] = `CU_OP.l_ctx;
  assign cncu_l_gen[p] = `CU_OP.l_gen;
  assign cncu_l_phase[p] = `CU_OP.l_phase;
  assign cncu_l_block[p] = `CU_OP.l_block;
  assign cncu_l_group[p] = `CU_OP.l_group;
  assign cncu_l_txn[p] = `CU_OP.l_txn;
  assign cncu_l_side[p] = `CU_OP.l_side;
  assign cncu_l_row[p] = `CU_OP.l_row;
  assign cncu_l_seq[p] = `CU_OP.l_seq;
  assign cncu_l_word[p] = `CU_OP.l_word;
  assign cncu_l_data[p] = `CU_OP.l_data;

  // The next MAC can be at the head when the last old VMERT arrives.
  // Attribute releases to the retained group, never to that new head.
  assign cncu_operand_wait[p] = `CU_ZVT.operand_wait;
  assign cncu_operand_hold[p] = `CU_ZVT.operand_hold;
  assign cncu_operand_consume[p] = `CU_OP.consume_fire;
  assign cncu_mac_ctx[p] = `CU_OP.mac_ctx_i;
  assign cncu_mac_gen[p] = `CU_OP.mac_gen_i;
  assign cncu_mac_phase[p] = `CU_OP.mac_phase_i;
  assign cncu_mac_block[p] = `CU_OP.mac_block_i;
  assign cncu_mac_group[p] = `CU_OP.mac_group_i;
  assign cncu_mac_tag[p] = `CU_OP.mac_tag_i;
  assign cncu_mac_txn[p] = `CU_OP.mac_txn_i;
  assign cncu_mac_step[p] = `CU_OP.step_o;
  assign cncu_operand_release[p] = `CU_OP.release_fire;
  for (genvar g=0;g<2;g++) begin : g_operand_group
    assign cncu_group_ctx[p][g] = `CU_OP.ctx_q[g];
    assign cncu_group_gen[p][g] = `CU_OP.gen_q[g];
    assign cncu_group_phase[p][g] = `CU_OP.phase_q[g];
    assign cncu_group_block[p][g] = `CU_OP.block_q[g];
    assign cncu_group_a_txn[p][g] = `CU_OP.txn_q[g][0];
    assign cncu_group_b_txn[p][g] = `CU_OP.txn_q[g][1];
    assign cncu_group_tag[p][g] = `CU_OP.last_tag_q[g];
`ifdef CN_CU_R5_EXEC
    assign cncu_group_incarnation[p][g] = `CU_OP.incarnation_q[g];
    assign cncu_group_slice[p][g] = `CU_OP.slice_q[g];
    assign cncu_group_slot[p][g] = `CU_OP.slot_q[g];
    assign cncu_group_rows[p][g] = `CU_OP.rows_limit_q[g];
    // Physical reuse counter, distinct from the retained owner's gen_q.
    assign cncu_group_generation[p][g] = `CU_OP.group_gen_q[g];
    assign cncu_group_live[p][g] = `CU_OP.live_q[g];
`endif
  end
  `undef CU_OP
  assign cncu_push[p] = `CU_ZVT.rs_push & `CU_ZVT.rs_ready;
  assign cncu_pop[p] = `CU_VME.uopVld & `CU_VME.uopRdy;
  assign cncu_pop_bank[p] = `CU_VME.cu_bank_i;
  assign cncu_pop_txn[p] = `CU_VME.cu_txn_i;
  for (genvar k=0;k<`ZVT_LMUL;k++) begin : g_pop
    assign cncu_pop_tag[p][k] = `CU_VME.uop[k].rob_tag;
    assign cncu_pop_child[p][k] = 8'(`CU_VME.uop[k].uop_index);
    assign cncu_pop_vl[p][k] = 8'(`CU_VME.uop[k].vl);
    assign cncu_pop_row[p][k] = 8'(`CU_VME.uop[k].tss.index);
    assign cncu_pop_key[p][k] = 32'({`CU_VME.uop[k].flush_gen, `CU_VME.uop[k].rob_entry,
                                     `CU_VME.uop[k].owner_id});
    // Before and after the stream source mux, in physical child order.
    for (genvar w=0;w<`VLEN/32;w++) begin : g_mac_word
      localparam int W = k*(`VLEN/32)+w;
      assign cncu_vrf_a[p][W] = `CU_ZVT.rs_head[k].vs2_data[32*w+:32];
      assign cncu_vrf_b[p][W] = `CU_ZVT.rs_head[k].vs1_data[32*w+:32];
      assign cncu_mac_a[p][W] = `CU_VME.uop[k].vs2_data[32*w+:32];
      assign cncu_mac_b[p][W] = `CU_VME.uop[k].vs1_data[32*w+:32];
    end
  end
  assign cncu_vmert[p] = `CU_VME.vmeRtVld && `CU_VME.vmeRtRdy;
  assign cncu_vmert_tag[p] = `CU_VME.vmeRt.rob_tag;
  assign cncu_commit_tag[p] = cu_phy_commit_tag[64*p+:64];
  assign cncu_settle[p] = u_vme_engine.u_settle.completion_valid_i[p];
  assign cncu_settle_tag[p] = u_vme_engine.u_settle.completion_tag_i[p];
  assign cncu_retire[p] = `CU_ZVT.retire_pop;
  assign cncu_retire_tag[p] = `CU_ZVT.retire_head.rob_tag;
  // D is the 32-bit MT -> staging transfer, not a request or a 128-bit
  // response. Preserve both handshake inputs even when no word transfers.
  assign cncu_bank_live[p] = `CU_VME.cu_bank_live;
  assign cncu_d_valid[p] = `CU_VME.u_cu_readout.rd_valid_o;
  assign cncu_d_ready[p] = `CU_VME.u_cu_readout.rd_ready_i;
  assign cncu_d_fire[p] = `CU_VME.cu_d_fire;
  assign cncu_d_txn[p] = `CU_VME.cu_d_txn;
  assign cncu_d_bank[p] = `CU_VME.cu_d_bank;
  assign cncu_d_row[p] = `CU_VME.cu_d_row;
  assign cncu_d_col[p] = `CU_VME.cu_d_col;
  assign cncu_d_beat[p] = {`CU_VME.u_cu_readout.rd_row_o, `CU_VME.u_cu_readout.rd_col_o};
  assign cncu_d_data[p] = `CU_VME.cu_d_data;
  // A response can outlive its RS head by many edges.
  assign cncu_drain_valid[p] = `CU_VME.res_vme2rvv_vld;
  assign cncu_drain_ready[p] = `CU_VME.res_vme2rvv_rdy;
  assign cncu_drain_tag[p] = `CU_VME.cu_drain_tag_o;
  assign cncu_drain_child[p] = 8'(`CU_VME.cu_drain_child_o);
  assign cncu_drain_last[p] = `CU_VME.cu_drain_last_o;
  assign cncu_drain_write[p] = `CU_VME.res_vme2rvv.w_valid;
  assign cncu_drain_key[p] = 32'({`CU_VME.res_vme2rvv.flush_gen, `CU_VME.res_vme2rvv.rob_entry,
                                  `CU_VME.res_vme2rvv.owner_id});
  assign cncu_writeback[p] = `CU_ZVT.drain_pop;
  assign cncu_writeback_tag[p] = `CU_ZVT.drain_head.tag;
  assign cncu_writeback_key[p] = 32'({`CU_ZVT.drain_head.result.flush_gen,
      `CU_ZVT.drain_head.result.rob_entry, `CU_ZVT.drain_head.result.owner_id});
  assign cncu_writeback_write[p] = `CU_ZVT.drain_head.result.w_valid;
  for (genvar w=0;w<4;w++) begin : g_drain_word
    assign cncu_drain_data[p][w] = `CU_VME.res_vme2rvv.w_data[32*w+:32];
    assign cncu_writeback_data[p][w] = `CU_ZVT.drain_head.result.w_data[32*w+:32];
  end
  for (genvar b=0;b<`NUM_BLK;b++) begin : g_block
    `define CU_BLK `CU_VME.zvtPeArray.peBlkID[b].peBlock
    `define CU_FP `CU_VME.fpexp[b]
    localparam int F = p*`NUM_BLK+b;
    wire [63:0] tag = `CU_BLK.blkCmd.vaInfo.rob_tag;
    wire accepted = `CU_BLK.blkCmdVld && `CU_BLK.blkCmdRdy && !`CU_BLK.flush &&
        !`CU_BLK.ctx_cancel_active_i[tag[`CN_OWNER_ID_WIDTH-1:0]] &&
        `CU_BLK.blkCmd.vaInfo.fsrcFmt == fpnew_pkg::FP16ALT;
    assign cncu_pe_mask[p][b] = accepted ? `CU_BLK.maskIn : '0;
    assign cncu_lanes[p][b] = $countones(cncu_pe_mask[p][b])/(`HWORD_WIDTH/`BYTE_WIDTH);
    assign cncu_pe_tag[p][b] = tag;
    assign cncu_pe_strip[p][b] = 32'(`CU_BLK.blkCmd.vaInfo.readMtId);
    assign cncu_pe_mt[p][b] = 32'(`CU_BLK.blkCmd.vaInfo.readMtIdx);
`ifdef CN_CU_R5_EXEC
    // The Task may mix VRF and preloaded chains. Match the retained
    // settlement, not the current selector or the program's capability.
    wire [cu_r5_slice_pkg::MAC_RECEIPTS-1:0] preload_match;
    for (genvar j=0;j<cu_r5_slice_pkg::MAC_RECEIPTS;j++)
      assign preload_match[j] = `CU_ZVT.u_operands.sb_live[j] &&
          `CU_ZVT.u_operands.sb_q[j].tag==tag && `CU_ZVT.u_operands.sb_q[j].preload;
    assign cncu_pe_stream[p][b] = |preload_match;
`else
    assign cncu_pe_stream[p][b] = cu_stream[tag[`CN_OWNER_ID_WIDTH-1:0]];
`endif
    for (genvar i=0;i<`TE/2*`COMPRATIO;i++) begin : g_pe_a
      assign cncu_pe_a[p][b][i] = `CU_BLK.blkCmd.vaInfo.va[i];
    end
    for (genvar j=0;j<`TE/2;j++) begin : g_pe_b
      assign cncu_pe_b[p][b][j] = `CU_BLK.blkCmd.vbInfo.vb[j];
    end
    assign cncu_fpexp[p][b] = `CU_VME.fpexpVld[b] && `CU_VME.fpexpRdy[b];
    assign cncu_fpexp_tag[p][b] = `CU_VME.fpexpTag[b];
    assign cncu_fpexp_owner[p][b] = `CU_FP.owner_id;
    assign cncu_fpexp_bits[p][b] = {`CU_FP.nv,`CU_FP.dz,`CU_FP.of,`CU_FP.uf,`CU_FP.nx};
    assign cncu_flags_tag[p][b] = cu_phy_flag_tag[64*F+:64];
    assign cncu_flags_bits[p][b] = cu_phy_flag_bits[5*F+:5];
    `undef CU_FP
    `undef CU_BLK
  end
  `undef CU_VME
  `undef CU_ZVT
end
`else
`define CU_PE `CU_BACKEND.vme.zvtPeArray
// All four PE blocks belong to ONE physical matrix instance. Sample each actual
// input separately: the stripmined blocks need not process the same strip this edge.
wire [511:0] cncu_lease_owner /*verilator public_flat*/ = u_cu_issue.lease_owner;
wire cncu_chain_live /*verilator public_flat*/ = u_cu_issue.lease_busy && u_cu_issue.lease_chain;
wire [63:0] cncu_phase /*verilator public_flat*/ = u_cu_issue.grant_id[u_cu_issue.lease_ctx];
wire cncu_phase_release /*verilator public_flat*/ = |u_cu_issue.phase_release;
wire cncu_settled /*verilator public_flat*/ = u_cu_issue.engine_closed_i[u_cu_issue.lease_ctx];
wire [31:0] cncu_chain_tag /*verilator public_flat*/ = u_cu_issue.chain_tag;
wire [5:0] cncu_chain /*verilator public_flat*/ = u_cu_issue.chain_number;
// T043-N: the leased chain's bank and its latched W6 allocation key, exactly
// as issued. The key identifies the record; it is not a static slot number.
wire cncu_chain_bank /*verilator public_flat*/ = u_cu_issue.chain_banks[u_cu_issue.lease_ctx][0];
wire [63:0] cncu_chain_slot /*verilator public_flat*/ = u_cu_issue.chain_keys[u_cu_issue.lease_ctx][0].local_event_id;
wire [63:0] cncu_chain_inc /*verilator public_flat*/ = u_cu_issue.chain_keys[u_cu_issue.lease_ctx][0].seq;
wire [63:0] cncu_chain_frame /*verilator public_flat*/ = u_cu_issue.chain_keys[u_cu_issue.lease_ctx][0].event_generation;
wire [63:0] cncu_chain_epoch /*verilator public_flat*/ = u_cu_issue.program_epoch_i[u_cu_issue.lease_ctx];
wire [31:0] cncu_lanes [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_seq [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_slot [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_gen [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_strip [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_mt [`NUM_BLK] /*verilator public_flat*/;
// T043-N: each accepted BF16 block handshake with its actual byte mask and
// full parent tag. cncu_lanes keeps its own formula so that an equal-popcount
// misalignment between the mask and its block stays observable.
wire [`NUM_BLK-1:0] cncu_pe_accept /*verilator public_flat*/;
wire [63:0] cncu_pe_tag [`NUM_BLK] /*verilator public_flat*/;
wire [63:0] cncu_pe_mask [`NUM_BLK] /*verilator public_flat*/;
for (genvar b=0;b<`NUM_BLK;b++) begin : g_cu_probe_mac
  `define CU_BLK `CU_PE.peBlkID[b].peBlock
  wire [`ROB_TAG_WIDTH-1:0] tag = `CU_BLK.blkCmd.vaInfo.rob_tag;
  wire [`CN_OWNER_ID_WIDTH-1:0] slot = tag[`CN_OWNER_ID_WIDTH-1:0];
  // The BF16 mask covers two bytes per valid element. Count effective operand
  // pairs, never padded rows, an offered command under stall, or cancel drains.
  assign cncu_lanes[b] = `CU_BLK.blkCmdVld && `CU_BLK.blkCmdRdy && !`CU_BLK.flush &&
      !`CU_BLK.ctx_cancel_active_i[slot] && `CU_BLK.blkCmd.vaInfo.fsrcFmt == fpnew_pkg::FP16ALT ?
      $countones(`CU_BLK.maskIn)/(`HWORD_WIDTH/`BYTE_WIDTH) : 0;
  assign cncu_pe_accept[b] = `CU_BLK.blkCmdVld && `CU_BLK.blkCmdRdy && !`CU_BLK.flush &&
      !`CU_BLK.ctx_cancel_active_i[slot] && `CU_BLK.blkCmd.vaInfo.fsrcFmt == fpnew_pkg::FP16ALT;
  assign cncu_pe_mask[b] = cncu_pe_accept[b] ? `CU_BLK.maskIn : '0;
  assign cncu_pe_tag[b] = tag;
  assign cncu_pe_seq[b]=tag[`CN_TAG_OP_SEQ_MSB:`CN_TAG_OP_SEQ_LSB];
  assign cncu_pe_slot[b]=32'(slot);
  assign cncu_pe_gen[b]=32'(tag[`CN_TAG_CTX_GEN_MSB:`CN_TAG_CTX_GEN_LSB]);
  assign cncu_pe_strip[b]=32'(`CU_BLK.blkCmd.vaInfo.readMtId);
  assign cncu_pe_mt[b]=32'(`CU_BLK.blkCmd.vaInfo.readMtIdx);
  `undef CU_BLK
end
`undef CU_PE
`endif
`undef CU_BACKEND
`undef CU_LED
