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
// V4-16 read-only physical Frame placement taps (zero functional fanout; COI-audited).
wire [CONTEXT_COUNT-1:0] cncu_v4_place_valid /*verilator public_flat*/ = ep_place_valid;
wire [63:0] cncu_v4_place_ctx_gen [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_v4_place_arena_gen [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_place_bank_base [CONTEXT_COUNT][4] /*verilator public_flat*/;
wire [31:0] cncu_v4_place_bank_bytes [CONTEXT_COUNT][4] /*verilator public_flat*/;
for (genvar v4pc = 0; v4pc < CONTEXT_COUNT; v4pc++) begin : g_v4_place_tap
  assign cncu_v4_place_ctx_gen[v4pc]   = ep_place_ctx_gen[v4pc*64 +: 64];
  assign cncu_v4_place_arena_gen[v4pc] = ep_place_arena_gen[v4pc*64 +: 64];
  for (genvar v4pb = 0; v4pb < 4; v4pb++) begin : g_v4_place_bank
    if (v4pb < BANKS) begin : g_has_bank
      assign cncu_v4_place_bank_base[v4pc][v4pb] =
          {{(32-BYTE_AW){1'b0}}, ep_place_bank_base[(v4pc*BANKS + v4pb)*BYTE_AW +: BYTE_AW]};
      assign cncu_v4_place_bank_bytes[v4pc][v4pb] =
          {{(32-BYTE_AW){1'b0}}, ep_place_bank_bytes[(v4pc*BANKS + v4pb)*BYTE_AW +: BYTE_AW]};
    end else begin : g_no_bank
      assign cncu_v4_place_bank_base[v4pc][v4pb]  = 32'd0;
      assign cncu_v4_place_bank_bytes[v4pc][v4pb] = 32'd0;
    end
  end
end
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

`ifdef CN_CU_V4_EXEC
// =========================================================================
// V4-08: §6 strictly read-only P1 observation side-stream taps.
// Every wire below is driven solely by pre-existing functional nets or the
// combinational cu_v4_probe_pack leaf; ZERO probe wire feeds functional RTL.
// =========================================================================

// ---- 1. W4 Payload taps (scalar req/rsp, l1_bank wfire/rissue/rfire,
//         3-way latched bank owners, store visibility, vec req/rsp, PE) ----
wire [CONTEXT_COUNT-1:0] cncu_v4_sreq_fire /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_sreq_write /*verilator public_flat*/;
wire [31:0] cncu_v4_sreq_addr [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_sreq_data [CONTEXT_COUNT] /*verilator public_flat*/;
wire [2:0]  cncu_v4_sreq_bc [CONTEXT_COUNT] /*verilator public_flat*/;
wire [87:0] cncu_v4_sreq_owner [CONTEXT_COUNT] /*verilator public_flat*/;

wire [CONTEXT_COUNT-1:0] cncu_v4_srsp_fire /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_srsp_write /*verilator public_flat*/;
wire [31:0] cncu_v4_srsp_data [CONTEXT_COUNT] /*verilator public_flat*/;
wire [1:0]  cncu_v4_srsp_status [CONTEXT_COUNT] /*verilator public_flat*/;
wire [3:0]  cncu_v4_srsp_err [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_srsp_pc [CONTEXT_COUNT] /*verilator public_flat*/;
wire [87:0] cncu_v4_srsp_owner [CONTEXT_COUNT] /*verilator public_flat*/;

wire [CONTEXT_COUNT-1:0] cncu_v4_bw_fire /*verilator public_flat*/;
wire [1:0]  cncu_v4_bw_src [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_bw_bank [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_bw_addr [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_bw_en [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_bw_data [CONTEXT_COUNT][8] /*verilator public_flat*/;
wire [63:0] cncu_v4_bw_txn [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_bw_last /*verilator public_flat*/;

// Aligned SRAM read issue (pre-increment rcur_bank/paddr/rbeat) vs delivery beat.
wire [CONTEXT_COUNT-1:0] cncu_v4_bri_fire /*verilator public_flat*/;
wire [1:0]  cncu_v4_bri_src [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_bri_bank [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_bri_addr [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_bri_en [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_v4_bri_txn [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_bri_last /*verilator public_flat*/;

wire [CONTEXT_COUNT-1:0] cncu_v4_brd_fire /*verilator public_flat*/;
wire [1:0]  cncu_v4_brd_src [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_v4_brd_txn [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_brd_ben [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_brd_data [CONTEXT_COUNT][8] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_brd_last /*verilator public_flat*/;

// 3-way latched bank requester provenance + store visibility pulses.
wire [CONTEXT_COUNT-1:0] cncu_v4_bact_s_valid /*verilator public_flat*/;
wire [87:0] cncu_v4_bact_s_owner [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_bact_s_write /*verilator public_flat*/;
wire [31:0] cncu_v4_bact_s_addr [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_bact_mfe_txn /*verilator public_flat*/ = u_mfeport.r_txn;
wire        cncu_v4_bact_mfe_write /*verilator public_flat*/ = u_mfeport.r_write;
wire [63:0] cncu_v4_bact_mfe_cgen [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_v4_bact_mfe_agen [CONTEXT_COUNT] /*verilator public_flat*/;
wire [87:0] cncu_v4_bact_v_owner [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_bact_v_write /*verilator public_flat*/;
wire [31:0] cncu_v4_bact_v_addr [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_bact_v_pc [CONTEXT_COUNT] /*verilator public_flat*/;

wire [CONTEXT_COUNT-1:0] cncu_v4_store_vis_scalar /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_store_vis_mfe /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_store_vis_vec /*verilator public_flat*/;

// Vector request/response payloads + real last-reader release on BOTH N=1 and N=2..4.
wire [CONTEXT_COUNT-1:0] cncu_v4_vreq_fire /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_vreq_write /*verilator public_flat*/;
wire [31:0] cncu_v4_vreq_addr [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_vreq_wmask [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_vreq_wdata [CONTEXT_COUNT][8] /*verilator public_flat*/;
wire [87:0] cncu_v4_vreq_owner [CONTEXT_COUNT] /*verilator public_flat*/;

wire [CONTEXT_COUNT-1:0] cncu_v4_vrsp_fire /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_vrsp_write /*verilator public_flat*/;
wire [31:0] cncu_v4_vrsp_addr [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_vrsp_bmask [CONTEXT_COUNT] /*verilator public_flat*/;
wire [1:0]  cncu_v4_vrsp_status [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cncu_v4_vrsp_data [CONTEXT_COUNT][8] /*verilator public_flat*/;
wire [87:0] cncu_v4_vrsp_owner [CONTEXT_COUNT] /*verilator public_flat*/;
wire        cncu_v4_half_release /*verilator public_flat*/ = u_cu_ingress.half_release;
wire        cncu_v4_rsp_is_preload /*verilator public_flat*/ = u_cu_ingress.rsp_is_preload;
wire        cncu_v4_rsp_src_kind /*verilator public_flat*/ = u_cu_ingress.rsp_source_kind;
wire [5:0]  cncu_v4_rsp_src_lock /*verilator public_flat*/ = u_cu_ingress.rsp_source_lock_id;
wire        cncu_v4_rsp_side /*verilator public_flat*/ = u_cu_ingress.rsp_side_obs;
wire [31:0] cncu_v4_rsp_move_txn /*verilator public_flat*/ = u_cu_ingress.rsp_move_txn;
wire        cncu_v4_rsp_ctx /*verilator public_flat*/ = u_cu_ingress.rsp_ctx_obs;
wire        cncu_v4_fill_is_preload /*verilator public_flat*/ = u_cu_ingress.fill_is_preload;
wire        cncu_v4_fill_src_kind /*verilator public_flat*/ = u_cu_ingress.fill_source_kind;
wire [5:0]  cncu_v4_fill_src_lock /*verilator public_flat*/ = u_cu_ingress.fill_source_lock_id;
wire        cncu_v4_fill_side /*verilator public_flat*/ = u_cu_ingress.fill_side;
wire [31:0] cncu_v4_fill_move_txn /*verilator public_flat*/ = u_cu_ingress.fill_move_txn;
wire        cncu_v4_fill_ctx /*verilator public_flat*/ = u_cu_ingress.fill_ctx_obs;

for (genvar v4c = 0; v4c < CONTEXT_COUNT; v4c++) begin : g_v4_probe_w4
  assign cncu_v4_sreq_fire[v4c]  = lsu_req_valid[v4c] && lsu_req_ready[v4c];
  assign cncu_v4_sreq_write[v4c] = lsu_req[v4c].write;
  assign cncu_v4_sreq_addr[v4c]  = lsu_req[v4c].address;
  assign cncu_v4_sreq_data[v4c]  = lsu_req[v4c].data;
  assign cncu_v4_sreq_bc[v4c]    = lsu_req[v4c].byte_count;
  assign cncu_v4_sreq_owner[v4c] = lsu_req[v4c].owner;

  assign cncu_v4_srsp_fire[v4c]   = smem_rsp_valid[v4c] && smem_rsp_ready[v4c];
  assign cncu_v4_srsp_write[v4c]  = smem_rsp_write[v4c];
  assign cncu_v4_srsp_data[v4c]   = smem_rsp_data[v4c*32 +: 32];
  assign cncu_v4_srsp_status[v4c] = smem_rsp_final[v4c*2 +: 2];
  assign cncu_v4_srsp_err[v4c]    = smem_rsp_err[v4c*4 +: 4];
  assign cncu_v4_srsp_pc[v4c]     = smem_rsp_pc[v4c*32 +: 32];
  assign cncu_v4_srsp_owner[v4c]  = {smem_rsp_owner_slot[v4c*32 +: 32],
                                     smem_rsp_owner_gen[v4c*16 +: 16],
                                     smem_rsp_owner_seq[v4c*32 +: 32],
                                     smem_rsp_owner_subop[v4c*8 +: 8]};

  wire [1:0] bank_src = {u_lsu.vec_own[v4c], u_lsu.spm_own[v4c]};
  assign cncu_v4_bw_fire[v4c] = u_lsu.ubank.wfire[v4c] && !u_lsu.ubank.req_accept[v4c];
  assign cncu_v4_bw_src[v4c]  = bank_src;
  assign cncu_v4_bw_bank[v4c] = 32'(u_lsu.ubank.wcur_bank[v4c]);
  assign cncu_v4_bw_addr[v4c] =
      {16'd0, u_lsu.ubank.paddr[v4c][u_lsu.ubank.wseg[v4c]][15:5], 5'd0} +
      (32'(u_lsu.ubank.wbeat[v4c]) << 5);
  assign cncu_v4_bw_en[v4c]   = u_lsu.ubank.wcur_en[v4c];
  assign cncu_v4_bw_txn[v4c]  = u_lsu.ubank.ptxn[v4c];
  assign cncu_v4_bw_last[v4c] = u_lsu.ubank.wlast_beat[v4c] && u_lsu.ubank.wlast_seg[v4c];

  assign cncu_v4_bri_fire[v4c] = u_lsu.ubank.rissue[v4c] && !u_lsu.ubank.req_accept[v4c];
  assign cncu_v4_bri_src[v4c]  = bank_src;
  assign cncu_v4_bri_bank[v4c] = 32'(u_lsu.ubank.rcur_bank[v4c]);
  assign cncu_v4_bri_addr[v4c] =
      {16'd0, u_lsu.ubank.paddr[v4c][u_lsu.ubank.rseg[v4c]][15:5], 5'd0} +
      (32'(u_lsu.ubank.rbeat[v4c]) << 5);
  assign cncu_v4_bri_en[v4c]   = u_lsu.ubank.rcur_en[v4c];
  assign cncu_v4_bri_txn[v4c]  = u_lsu.ubank.ptxn[v4c];
  assign cncu_v4_bri_last[v4c] = u_lsu.ubank.rlast_seg[v4c] && u_lsu.ubank.rlast_beat[v4c];

  assign cncu_v4_brd_fire[v4c] = u_lsu.ubank.rfire[v4c];
  assign cncu_v4_brd_src[v4c]  = bank_src;
  assign cncu_v4_brd_txn[v4c]  = u_lsu.ubank.out_txn[v4c];
  assign cncu_v4_brd_ben[v4c]  = u_lsu.ubank.out_ben[v4c];
  assign cncu_v4_brd_last[v4c] = u_lsu.ubank.out_last[v4c];

  wire bact_ok = (u_lsu.b_act[v4c] != u_lsu.NONE);
  wire [c031_lsu_pkg::RECORD_W-1:0] bact_idx = bact_ok ?
      u_lsu.b_act[v4c][c031_lsu_pkg::RECORD_W-1:0] : '0;
  assign cncu_v4_bact_s_valid[v4c] = bact_ok;
  assign cncu_v4_bact_s_owner[v4c] = bact_ok ? u_lsu.s_owner[v4c][bact_idx] : '0;
  assign cncu_v4_bact_s_write[v4c] = bact_ok ? u_lsu.s_write[v4c][bact_idx] : 1'b0;
  assign cncu_v4_bact_s_addr[v4c]  = bact_ok ? u_lsu.s_addr[v4c][bact_idx]  : 32'd0;
  assign cncu_v4_bact_mfe_cgen[v4c] = u_mfeport.f_ctxgen[v4c];
  assign cncu_v4_bact_mfe_agen[v4c] = u_mfeport.f_arenagen[v4c];
  assign cncu_v4_bact_v_owner[v4c] = u_lsu.v_owner[v4c];
  assign cncu_v4_bact_v_write[v4c] = u_lsu.v_write[v4c];
  assign cncu_v4_bact_v_addr[v4c]  = u_lsu.v_addr[v4c];
  assign cncu_v4_bact_v_pc[v4c]    = u_lsu.v_pc[v4c];

  // Store visibility: terminal bank release only for actual write holders.
  assign cncu_v4_store_vis_scalar[v4c] =
      u_lsu.ba_finack[v4c] && !u_lsu.vec_own[v4c] && !u_lsu.spm_own[v4c] &&
      u_lsu.ubank.pwrite[v4c];
  assign cncu_v4_store_vis_mfe[v4c] = u_lsu.spm_rel[v4c] && u_lsu.ubank.pwrite[v4c];
  assign cncu_v4_store_vis_vec[v4c] =
      u_lsu.vec_rel[v4c] && u_lsu.v_write[v4c] &&
      (u_lsu.v_cursor[v4c] == 6'(c031_lsu_pkg::VEC_BYTES));

  assign cncu_v4_vreq_fire[v4c]  = vec_valid[v4c] && vec_ready[v4c];
  assign cncu_v4_vreq_write[v4c] = vec_req[v4c].write;
  assign cncu_v4_vreq_addr[v4c]  = vec_req[v4c].address;
  assign cncu_v4_vreq_wmask[v4c] = vec_req[v4c].wmask;
  assign cncu_v4_vreq_owner[v4c] = vec_req[v4c].owner;

  assign cncu_v4_vrsp_fire[v4c]   = vec_rsp_valid[v4c] && vec_rsp_ready[v4c];
  assign cncu_v4_vrsp_write[v4c]  = u_lsu.v_write[v4c];
  assign cncu_v4_vrsp_addr[v4c]   = u_lsu.v_addr[v4c];
  assign cncu_v4_vrsp_bmask[v4c]  = vec_rsp[v4c].bmask;
  assign cncu_v4_vrsp_status[v4c] = vec_rsp[v4c].final_state;
  assign cncu_v4_vrsp_owner[v4c]  = vec_rsp[v4c].owner;

  for (genvar v4w = 0; v4w < 8; v4w++) begin : g_v4_w4_words
    assign cncu_v4_bw_data[v4c][v4w]    = u_lsu.bw_data[v4c][32*v4w +: 32];
    assign cncu_v4_brd_data[v4c][v4w]   = u_lsu.ubank.out_data[v4c][32*v4w +: 32];
    assign cncu_v4_vreq_wdata[v4c][v4w] = vec_req[v4c].wdata[32*v4w +: 32];
    assign cncu_v4_vrsp_data[v4c][v4w]  = vec_rsp[v4c].data[32*v4w +: 32];
  end
end

// ---- 2. W1 Link-Beat, Channel-2 Program Residency & Tile Budget taps ----
wire        cncu_v4_g2t_ctrl_fire /*verilator public_flat*/ = g2t_valid[0] && g2t_ready[0];
wire        cncu_v4_t2g_ctrl_fire /*verilator public_flat*/ = t2g_valid[0] && t2g_ready[0];
wire        cncu_v4_t2g_evt_fire  /*verilator public_flat*/ = t2g_valid[1] && t2g_ready[1];
wire [63:0] cncu_v4_g2t_ctrl_w [17] /*verilator public_flat*/;
wire [63:0] cncu_v4_t2g_ctrl_w [17] /*verilator public_flat*/;
wire [63:0] cncu_v4_t2g_evt_w  [17] /*verilator public_flat*/;
for (genvar v4lw = 0; v4lw < 17; v4lw++) begin : g_v4_link_words
  assign cncu_v4_g2t_ctrl_w[v4lw] = g2t_frame_flat[0*1088 + 64*v4lw +: 64];
  assign cncu_v4_t2g_ctrl_w[v4lw] = t2g_frame_flat[0*1088 + 64*v4lw +: 64];
  assign cncu_v4_t2g_evt_w[v4lw]  = t2g_frame_flat[1*1088 + 64*v4lw +: 64];
end

wire        cncu_v4_g2t_prog_fire /*verilator public_flat*/ = g2t_valid[2] && g2t_ready[2];
wire [63:0] cncu_v4_g2t_prog_w0 /*verilator public_flat*/ = g2t_frame_flat[2*1088 + 0   +: 64];
wire [63:0] cncu_v4_g2t_prog_w1 /*verilator public_flat*/ = g2t_frame_flat[2*1088 + 64  +: 64];
wire        cncu_v4_t2g_prog_fire /*verilator public_flat*/ = t2g_valid[2] && t2g_ready[2];
wire [63:0] cncu_v4_t2g_prog_w0 /*verilator public_flat*/ = t2g_frame_flat[2*1088 + 0   +: 64];
wire [63:0] cncu_v4_t2g_prog_w1 /*verilator public_flat*/ = t2g_frame_flat[2*1088 + 64  +: 64];

wire        cncu_v4_prog_setup_fire /*verilator public_flat*/ = setup_valid_i && setup_ready_o;
wire [63:0] cncu_v4_prog_setup_epoch /*verilator public_flat*/ = setup_program_epoch_i64;
wire [63:0] cncu_v4_prog_setup_slot /*verilator public_flat*/ = setup_slot_i64;
wire [PROG_SLOTS-1:0] cncu_v4_prog_resident /*verilator public_flat*/ = is_resident;
wire [PROG_SLOTS-1:0] cncu_v4_prog_ready /*verilator public_flat*/ = is_ready;
wire [PROG_SLOTS-1:0] cncu_v4_prog_slot_valid /*verilator public_flat*/ = is_slot_valid;
wire [63:0] cncu_v4_prog_ident_epoch [PROG_SLOTS] /*verilator public_flat*/;
for (genvar v4s = 0; v4s < PROG_SLOTS; v4s++) begin : g_v4_prog_ident
  assign cncu_v4_prog_ident_epoch[v4s] = ident_epoch[v4s*64 +: 64];
end

wire [1:0]  cncu_v4_task_pairs [CONTEXT_COUNT] /*verilator public_flat*/;
wire [3:0]  cncu_v4_phase_grant_mask [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cncu_v4_ctx_epoch [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cncu_v4_ctx_live /*verilator public_flat*/ = cu_live;
wire [CONTEXT_COUNT-1:0] cncu_v4_ctx_active_phase /*verilator public_flat*/ = u_cu_issue.active;
wire [CONTEXT_COUNT-1:0] cncu_v4_phase_open_vec /*verilator public_flat*/ = u_cu_issue.grant;
wire [CONTEXT_COUNT-1:0] cncu_v4_phase_rel_vec /*verilator public_flat*/ = u_cu_issue.phase_release;
wire [CONTEXT_COUNT-1:0] cncu_v4_last_use_locked /*verilator public_flat*/ = u_cu_issue.v4_last_use_locked_o;
wire        cncu_v4_lu_fire       /*verilator public_flat*/ = cu_v4_lu_valid_o && cu_v4_lu_ready_i;
wire [63:0] cncu_v4_lu_ctx_slot   /*verilator public_flat*/ = cu_v4_lu_ctx_slot_o;
wire [63:0] cncu_v4_lu_ctx_gen    /*verilator public_flat*/ = cu_v4_lu_ctx_gen_o;
wire [63:0] cncu_v4_lu_prog_epoch /*verilator public_flat*/ = cu_v4_lu_prog_epoch_o;
wire [63:0] cncu_v4_lu_ticket_key /*verilator public_flat*/ = cu_v4_lu_ticket_key_o;
wire        cncu_v4_retired_fire /*verilator public_flat*/ = ep_ctx_retired;
wire [63:0] cncu_v4_retired_slot /*verilator public_flat*/ = ep_retired_slot;
wire [63:0] cncu_v4_retired_gen /*verilator public_flat*/ = ep_retired_generation;
wire [63:0] cncu_v4_retired_arena /*verilator public_flat*/ = ep_retired_arena;
for (genvar v4c = 0; v4c < CONTEXT_COUNT; v4c++) begin : g_v4_w1_ctx
  assign cncu_v4_task_pairs[v4c] = 2'(cu_task_pairs[v4c]);
  assign cncu_v4_phase_grant_mask[v4c] = 4'(u_cu_issue.u_group.instances_o[v4c]);
  assign cncu_v4_ctx_epoch[v4c] = cu_epoch_full[v4c];
end

// ---- 3. MFE / W6 taps (unmasked wait_release & immutable 512-bit ledger owner on N=1..4) ----
localparam int V4_EV_KEY_W = $bits(c033_event_pkg::event_key_t);
wire        cncu_v4_w6_alloc /*verilator public_flat*/ = u_events.alloc_fire;
wire [31:0] cncu_v4_w6_alloc_tag /*verilator public_flat*/ = `CU_LED.txn_o;
wire [V4_EV_KEY_W-1:0] cncu_v4_w6_alloc_key /*verilator public_flat*/ = u_events.alloc_key_i;
wire [511:0] cncu_v4_w6_alloc_owner /*verilator public_flat*/ = `CU_LED.submit_owner_i;

wire        cncu_v4_w6_fire /*verilator public_flat*/ = u_events.comp_fire;
wire [EV_SOURCES-1:0] cncu_v4_w6_source /*verilator public_flat*/ = u_events.comp_ready_o;
wire [V4_EV_KEY_W-1:0] cncu_v4_w6_key /*verilator public_flat*/ = u_events.comp_g.key;
wire [2:0]  cncu_v4_w6_status /*verilator public_flat*/ = u_events.comp_g.status;
wire        cncu_v4_w6_apply /*verilator public_flat*/ = u_events.comp_apply;
wire [511:0] cncu_v4_w6_pub_owner /*verilator public_flat*/ = `CU_LED.publish_owner_o;
wire [31:0] cncu_v4_w6_pub_tag /*verilator public_flat*/ =
    (`CU_LED.pr >= 0) ? `CU_LED.tag[`CU_LED.pr] : 32'd0;

wire        cncu_v4_w6_wait_park /*verilator public_flat*/ = u_cu_issue.wait_taken && ev_wait_park;
wire [V4_EV_KEY_W-1:0] cncu_v4_w6_wait_key /*verilator public_flat*/ = u_events.wait_keys_i[0];
wire        cncu_v4_w6_wait_ctx /*verilator public_flat*/ = hx_ctx;
wire [511:0] cncu_v4_w6_wait_owner /*verilator public_flat*/ = u_cu_issue.owner_i[hx_ctx];

// Unmasked wait_release: never gated by cu_stream so VRF waits are always captured.
wire [CONTEXT_COUNT-1:0] cncu_v4_w6_wait_rel /*verilator public_flat*/ = u_cu_issue.release_valid;
wire [CONTEXT_COUNT-1:0] cncu_v4_w6_wait_rel_ok /*verilator public_flat*/ = u_cu_issue.wait_success;
wire [V4_EV_KEY_W-1:0] cncu_v4_w6_wait_rel_key [CONTEXT_COUNT] /*verilator public_flat*/;
wire [511:0] cncu_v4_w6_wait_rel_owner [CONTEXT_COUNT] /*verilator public_flat*/;
for (genvar v4c = 0; v4c < CONTEXT_COUNT; v4c++) begin : g_v4_w6_rel
  assign cncu_v4_w6_wait_rel_key[v4c] = u_cu_issue.release_key[v4c];
  assign cncu_v4_w6_wait_rel_owner[v4c] = u_cu_issue.owner_i[v4c];
end

// Immutable 512-bit ledger owner & base offsets per MFE tracker slot.
logic [511:0] cncu_v4_mfe_owner [MFE_INFLIGHT] /*verilator public_flat*/;
logic [MFE_INFLIGHT-1:0] cncu_v4_mfe_owner_hit /*verilator public_flat*/;
wire [31:0] cncu_v4_mfe_boff [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_v4_mfe_local [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_v4_mfe_moved [MFE_INFLIGHT] /*verilator public_flat*/;
wire [31:0] cncu_v4_mfe_bytes [MFE_INFLIGHT] /*verilator public_flat*/;
for (genvar v4r = 0; v4r < MFE_INFLIGHT; v4r++) begin : g_v4_mfe_owner
  assign cncu_v4_mfe_boff[v4r]  = u_mfe.r_boff[v4r];
  assign cncu_v4_mfe_local[v4r] = u_mfe.r_local[v4r];
  assign cncu_v4_mfe_moved[v4r] = u_mfe.r_moved[v4r];
  assign cncu_v4_mfe_bytes[v4r] = u_mfe.r_bytes[v4r];
  always_comb begin
    cncu_v4_mfe_owner[v4r] = '0;
    cncu_v4_mfe_owner_hit[v4r] = 1'b0;
    for (int k = 0; k < CONTEXT_COUNT * 32; k++) begin
      if (!cncu_v4_mfe_owner_hit[v4r] &&
          `CU_LED.state[k] != 2'd0 && `CU_LED.is_move[k] &&
          `CU_LED.tag[k] == u_mfe.u_tracker.etxn[v4r]) begin
        cncu_v4_mfe_owner[v4r] = `CU_LED.owner[k];
        cncu_v4_mfe_owner_hit[v4r] = 1'b1;
      end
    end
  end
end

// ---- 4. UCE Return taps (non-VME RVV PU->ROB returns, zero double-count with VME) ----
wire [31:0] cncu_v4_tag_seq_lsb /*verilator public_flat*/ = 32'(`CN_TAG_OP_SEQ_LSB);
wire [31:0] cncu_v4_tag_gen_lsb /*verilator public_flat*/ = 32'(`CN_TAG_CTX_GEN_LSB);
wire [`NUM_PU-1:0] cncu_v4_rvv_pu_fire /*verilator public_flat*/;
wire [63:0]        cncu_v4_rvv_pu_tag [`NUM_PU] /*verilator public_flat*/;
wire [7:0]         cncu_v4_rvv_pu_ctx [`NUM_PU] /*verilator public_flat*/;
for (genvar v4u = 0; v4u < `NUM_PU; v4u++) begin : g_v4_rvv_pu_ret
  localparam int V4_CW = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT);
  wire [`ROB_DEPTH_WIDTH-1:0] pu_re = `CU_BACKEND.res_pu2arb[v4u].rob_entry;
  // Index `NUM_LSU in res_valid_pu2arb is res_vme2rvv_vld (reported separately as VME drain).
  assign cncu_v4_rvv_pu_fire[v4u] =
      (v4u != `NUM_LSU) &&
      `CU_BACKEND.res_valid_pu2arb[v4u] && `CU_BACKEND.res_ready_arb2pu[v4u];
  if (CONTEXT_COUNT <= 1) begin : g_pu_c1
    assign cncu_v4_rvv_pu_tag[v4u] = cnpr_rvv_rob_tag[0][pu_re];
    assign cncu_v4_rvv_pu_ctx[v4u] = 8'd0;
  end else begin : g_pu_cn
    wire [V4_CW-1:0] pu_c = `CU_BACKEND.res_pu2arb[v4u].owner_id[V4_CW-1:0];
    assign cncu_v4_rvv_pu_tag[v4u] = cnpr_rvv_rob_tag[pu_c][pu_re];
    assign cncu_v4_rvv_pu_ctx[v4u] = 8'(`CU_BACKEND.res_pu2arb[v4u].owner_id);
  end
end

// ---- 5. Stall & AM taps + cu_v4_probe_pack instantiation (N=1 and N=2..4 unified) ----
`ifdef CN_CU_MULTI
localparam int V4_PROBE_INST = `CN_CU_INSTANCES;
`else
localparam int V4_PROBE_INST = 1;
`endif

wire [V4_PROBE_INST-1:0] cncu_v4_inst_mapped /*verilator public_flat*/;
wire                     cncu_v4_inst_ctx [V4_PROBE_INST] /*verilator public_flat*/;
wire [5:0]               cncu_v4_inst_cursor [V4_PROBE_INST][2] /*verilator public_flat*/;
wire [31:0]              cncu_v4_inst_ggen [V4_PROBE_INST][2] /*verilator public_flat*/;
wire                     cncu_v4_pe_eff [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
wire                     cncu_v4_pe_preload [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
wire                     cncu_v4_pe_vrf [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
wire                     cncu_v4_pe_diag [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
wire [9:0]               cncu_v4_stall_bits [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
wire                     cncu_v4_any_stall [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
wire [63:0]              cncu_v4_pe_raw_mask [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
wire [31:0]              cncu_v4_pe_eff_lanes [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
logic                    cncu_v4_pe_group [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
logic [31:0]             cncu_v4_pe_ggen [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;
logic [5:0]              cncu_v4_pe_block [V4_PROBE_INST][`NUM_BLK] /*verilator public_flat*/;

`ifdef CN_CU_MULTI
wire        cncu_v4_chain_started [CONTEXT_COUNT][4] /*verilator public_flat*/;
wire [31:0] cncu_v4_chain_tag     [CONTEXT_COUNT][4] /*verilator public_flat*/;
wire [5:0]  cncu_v4_chain_num     [CONTEXT_COUNT][4] /*verilator public_flat*/;
wire        cncu_v4_chain_bank    [CONTEXT_COUNT][4] /*verilator public_flat*/;
for (genvar v4c = 0; v4c < CONTEXT_COUNT; v4c++) begin : g_v4_probe_chain_tbl
  for (genvar v4s = 0; v4s < 4; v4s++) begin : g_v4_probe_chain_slot
    assign cncu_v4_chain_started[v4c][v4s] = u_cu_issue.active[v4c] && u_cu_issue.started[v4c][v4s];
    assign cncu_v4_chain_tag[v4c][v4s]     = u_cu_issue.chain_tags[v4c][v4s];
    assign cncu_v4_chain_num[v4c][v4s]     = u_cu_issue.chain_numbers[v4c][v4s];
    assign cncu_v4_chain_bank[v4c][v4s]    = u_cu_issue.chain_banks[v4c][v4s];
  end
end
`endif

`ifndef CN_CU_MULTI
// N=1 operand store, VME returns, and real MT drain (zvtCtrl.isMv2Rvv) taps.
wire        cncu_v4_n1_fill_fire /*verilator public_flat*/ = `CU_BACKEND.u_operands.fill_fire;
wire        cncu_v4_n1_fill_ctx /*verilator public_flat*/ = `CU_BACKEND.u_operands.fill_ctx_i;
wire [15:0] cncu_v4_n1_fill_gen /*verilator public_flat*/ = `CU_BACKEND.u_operands.fill_gen_i;
wire        cncu_v4_n1_fill_side /*verilator public_flat*/ = `CU_BACKEND.u_operands.fill_side_i;
wire [31:0] cncu_v4_n1_fill_txn /*verilator public_flat*/ = `CU_BACKEND.u_operands.fill_txn_i;
wire        cncu_v4_n1_l_fire /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_fire;
wire        cncu_v4_n1_l_ctx /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_ctx;
wire [15:0] cncu_v4_n1_l_gen /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_gen;
wire        cncu_v4_n1_l_side /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_side;
wire [31:0] cncu_v4_n1_l_txn /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_txn;
wire        cncu_v4_n1_l_group /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_group;
wire [5:0]  cncu_v4_n1_l_block /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_block;
wire [4:0]  cncu_v4_n1_l_row /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_row;
wire [2:0]  cncu_v4_n1_l_word /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_word;
wire [31:0] cncu_v4_n1_l_data /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_data;
wire [31:0] cncu_v4_n1_l_slice /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_slice;
wire [63:0] cncu_v4_n1_l_incarnation /*verilator public_flat*/ = `CU_BACKEND.u_operands.l_incarnation;
wire        cncu_v4_n1_fill_group /*verilator public_flat*/ = `CU_BACKEND.u_operands.fill_group_i;
wire [5:0]  cncu_v4_n1_fill_block /*verilator public_flat*/ = `CU_BACKEND.u_operands.fill_block_i;
wire [4:0]  cncu_v4_n1_fill_row /*verilator public_flat*/ = `CU_BACKEND.u_operands.fill_row_i;
wire        cncu_v4_n1_mac_group /*verilator public_flat*/ = `CU_BACKEND.u_operands.mac_group_i;
wire        cncu_v4_n1_consume /*verilator public_flat*/ =
    `CU_BACKEND.n1_rt_admit && `CU_BACKEND.n1_mac_active;
wire [63:0] cncu_v4_n1_consume_tag /*verilator public_flat*/ = `CU_BACKEND.uop_zvt[0].rob_tag;
wire        cncu_v4_n1_preload /*verilator public_flat*/ = `CU_BACKEND.n1_operand_preload;
wire [31:0] cncu_v4_n1_mac_a [`TE] /*verilator public_flat*/;
wire [31:0] cncu_v4_n1_mac_b [`TE] /*verilator public_flat*/;
for (genvar v4k = 0; v4k < `ZVT_LMUL; v4k++) begin : g_v4_n1_mac_ab
  for (genvar v4w = 0; v4w < `VLEN/32; v4w++) begin : g_v4_n1_w
    localparam int V4W = v4k * (`VLEN/32) + v4w;
    assign cncu_v4_n1_mac_a[V4W] = `CU_BACKEND.uop_zvt[v4k].vs2_data[32*v4w +: 32];
    assign cncu_v4_n1_mac_b[V4W] = `CU_BACKEND.uop_zvt[v4k].vs1_data[32*v4w +: 32];
  end
end
wire        cncu_v4_n1_vmert /*verilator public_flat*/ =
    `CU_BACKEND.vme.vmeRtVld && `CU_BACKEND.vme.vmeRtRdy;
wire [63:0] cncu_v4_n1_vmert_tag /*verilator public_flat*/ = `CU_BACKEND.vme.vmeRt.rob_tag;
// V4-13: UCE vme_drain return from u_n1_drain pop (matches MULTI writeback).
wire        cncu_v4_n1_drain_fire /*verilator public_flat*/ = `CU_BACKEND.n1_drain_pop;
wire [63:0] cncu_v4_n1_drain_tag /*verilator public_flat*/ = `CU_BACKEND.n1_drain_head.tag;
// V4-13: Real 32-bit cu_am_readout beat on single-VME dual-AM.
wire        cncu_v4_n1_d_fire /*verilator public_flat*/ = `CU_BACKEND.vme.cu_d_fire;
wire        cncu_v4_n1_d_bank /*verilator public_flat*/ = `CU_BACKEND.vme.cu_d_bank;
wire [31:0] cncu_v4_n1_d_row /*verilator public_flat*/ = 32'(`CU_BACKEND.vme.cu_d_row);
wire [31:0] cncu_v4_n1_d_data /*verilator public_flat*/ = `CU_BACKEND.vme.cu_d_data;
wire [31:0] cncu_v4_n1_d_txn /*verilator public_flat*/ = `CU_BACKEND.vme.cu_d_txn;
logic [5:0]  cncu_v4_n1_d_chain /*verilator public_flat*/;
logic        cncu_v4_n1_d_ctx /*verilator public_flat*/;
logic [15:0] cncu_v4_n1_d_gen /*verilator public_flat*/;
logic        cncu_v4_n1_d_hit /*verilator public_flat*/;
always_comb begin : v4_n1_d_lookup
  automatic logic [31:0] dtxn;
  dtxn = `CU_BACKEND.vme.cu_d_txn;
  cncu_v4_n1_d_hit   = 1'b0;
  cncu_v4_n1_d_chain = 6'd0;
  cncu_v4_n1_d_ctx   = 1'b0;
  cncu_v4_n1_d_gen   = 16'd0;
  for (int c = 0; c < CONTEXT_COUNT; c++) begin
    for (int s = 0; s < 4; s++) begin
      if (!cncu_v4_n1_d_hit && u_cu_issue.active[c] && u_cu_issue.started[c][s] &&
          u_cu_issue.chain_tags[c][s] == dtxn) begin
        cncu_v4_n1_d_hit   = 1'b1;
        cncu_v4_n1_d_chain = u_cu_issue.chain_numbers[c][s];
        cncu_v4_n1_d_ctx   = 1'(c);
        cncu_v4_n1_d_gen   = u_cu_issue.grant_owner[c].ctx.ctx_generation[15:0];
      end
    end
  end
end
// V4-13: Per-PE-block bank and logical chain resolved strictly from n1_parent_q + active started slots.
logic        cncu_v4_n1_pe_bank [`NUM_BLK] /*verilator public_flat*/;
logic [5:0]  cncu_v4_n1_pe_chain [`NUM_BLK] /*verilator public_flat*/;
wire [31:0]  cncu_v4_n1_pe_a [`NUM_BLK][`TE/2*`COMPRATIO] /*verilator public_flat*/;
wire [31:0]  cncu_v4_n1_pe_b [`NUM_BLK][`TE/2] /*verilator public_flat*/;
for (genvar v4pb = 0; v4pb < `NUM_BLK; v4pb++) begin : g_v4_n1_pe_ab
  for (genvar v4i = 0; v4i < `TE/2*`COMPRATIO; v4i++) begin : g_v4_n1_pe_a
    assign cncu_v4_n1_pe_a[v4pb][v4i] =
        `CU_BACKEND.vme.zvtPeArray.peBlkID[v4pb].peBlock.blkCmd.vaInfo.va[v4i];
  end
  for (genvar v4j = 0; v4j < `TE/2; v4j++) begin : g_v4_n1_pe_b
    assign cncu_v4_n1_pe_b[v4pb][v4j] =
        `CU_BACKEND.vme.zvtPeArray.peBlkID[v4pb].peBlock.blkCmd.vbInfo.vb[v4j];
  end
end
for (genvar v4pb = 0; v4pb < `NUM_BLK; v4pb++) begin : g_v4_n1_pe_meta
  wire [63:0] ptag = `CU_BACKEND.vme.zvtPeArray.peBlkID[v4pb].peBlock.blkCmd.vaInfo.rob_tag;
  wire [4:0]  pslot = ptag[4:0];
  wire        pctx = ptag[0];
  wire        pvalid = `CU_BACKEND.n1_parent_q[pslot].valid &&
                       (`CU_BACKEND.n1_parent_q[pslot].tag == ptag);
  wire        pbank = pvalid ? `CU_BACKEND.n1_parent_q[pslot].bank : 1'b0;
  wire [31:0] ptxn  = pvalid ? `CU_BACKEND.n1_parent_q[pslot].txn  : 32'd0;
  always_comb begin
    automatic logic found;
    found = 1'b0;
    cncu_v4_n1_pe_bank[v4pb]  = pbank;
    cncu_v4_n1_pe_chain[v4pb] = 6'd0;
    if (pvalid) begin
      for (int s = 0; s < 4; s++) begin
        if (!found && u_cu_issue.active[pctx] && u_cu_issue.started[pctx][s] &&
            u_cu_issue.chain_tags[pctx][s] == ptxn) begin
          found = 1'b1;
          cncu_v4_n1_pe_chain[v4pb] = u_cu_issue.chain_numbers[pctx][s];
        end
      end
      if (!found && u_cu_issue.active[pctx] && u_cu_issue.started[pctx][{pbank, 1'b0}]) begin
        cncu_v4_n1_pe_chain[v4pb] = u_cu_issue.chain_numbers[pctx][{pbank, 1'b0}];
      end
    end
  end
end
`endif

for (genvar v4p = 0; v4p < V4_PROBE_INST; v4p++) begin : g_v4_probe_inst
  wire [3:0] g0_mask = 4'(u_cu_issue.u_group.instances_o[0]);
  wire [3:0] g1_mask = 4'(u_cu_issue.u_group.instances_o[1]);
  wire owned_by_0 = g0_mask[v4p];
  wire owned_by_1 = g1_mask[v4p];
  wire mapped = owned_by_0 || owned_by_1;
  wire owner_c = owned_by_1 && !owned_by_0;
  assign cncu_v4_inst_mapped[v4p] = mapped;
  assign cncu_v4_inst_ctx[v4p] = owner_c;

`ifdef CN_CU_MULTI
  `define V4_ZVT `CU_BACKEND.g_cu_zvt[v4p]
  `define V4_VME `V4_ZVT.vme
  `define V4_OP  `V4_ZVT.u_operands
`else
  `define V4_VME `CU_BACKEND.vme
  `define V4_OP  `CU_BACKEND.u_operands
`endif

  for (genvar v4g = 0; v4g < 2; v4g++) begin : g_v4_inst_grp
    assign cncu_v4_inst_cursor[v4p][v4g] = `V4_OP.cursor_q[v4g];
    assign cncu_v4_inst_ggen[v4p][v4g]   = `V4_OP.group_gen_q[v4g];
  end

  // Per-owner_c 10 canonical stall bits (cu_v4_control_and_probe.yaml:128).
`ifdef CN_CU_MULTI
  wire st_no_parent = mapped &&
      ((cu_pending[owner_c] && !cu_select_fire) ||
       (!`V4_ZVT.rs_empty[0] && !`V4_ZVT.head_match));
  wire st_missing_row = mapped && `V4_ZVT.operand_wait;
  wire st_am_seed = mapped &&
      (`V4_VME.cu_d_hazard || (`V4_VME.uopVld[0] && !`V4_VME.uopRdy[0] && `V4_VME.peBusy));
  wire st_return = mapped &&
      ((`V4_VME.res_vme2rvv_vld && !`V4_VME.res_vme2rvv_rdy) ||
       (`V4_VME.u_cu_readout.rd_valid_o && !`V4_VME.u_cu_readout.rd_ready_i) ||
       (`V4_VME.vmeRtVld && !`V4_VME.vmeRtRdy));
  wire st_credit = mapped &&
      (!`V4_ZVT.rt_credit ||
       (u_cu_issue.u_ledger.reserve_request &&
        ((u_cu_issue.u_ledger.sr / 32) == int'(owner_c)) &&
        (!u_cu_issue.u_ledger.credit_available || !u_cu_issue.alloc_can_i)));
`else
  wire st_no_parent = mapped &&
      (vme_e1_parked[owner_c] ||
       (!`CU_BACKEND.fifo_almost_empty_rs2zvt[0] && !`CU_BACKEND.n1_head_match));
  wire st_missing_row = mapped && `CU_BACKEND.n1_operand_wait;
  wire st_am_seed = mapped &&
      (`V4_VME.cu_d_hazard || (`V4_VME.uopVld[0] && !`V4_VME.uopRdy[0] && `V4_VME.peBusy));
  wire st_return = mapped &&
      ((`V4_VME.res_vme2rvv_vld && !`V4_VME.res_vme2rvv_rdy) ||
       (`V4_VME.u_cu_readout.rd_valid_o && !`V4_VME.u_cu_readout.rd_ready_i) ||
       (`V4_VME.vmeRtVld && !`V4_VME.vmeRtRdy));
  wire st_credit = mapped &&
      (!`CU_BACKEND.n1_rt_credit ||
       (u_cu_issue.u_ledger.reserve_request &&
        ((u_cu_issue.u_ledger.sr / 32) == int'(owner_c)) &&
        (!u_cu_issue.u_ledger.credit_available || !u_cu_issue.alloc_can_i)));
`endif
  wire st_issue = mapped && (cnpr_core_issue_ctx == owner_c) &&
      |(cnpr_disp_valid & ~cnpr_disp_ready);
  wire st_rs_rob = mapped && `CU_BACKEND.dp_any_elig &&
      (`CU_BACKEND.dp_ctx == int'(owner_c)) &&
      |(`CU_BACKEND.u_dispatch.u_ctrl.uop_valid &
        (~`CU_BACKEND.uop_ready_rob2dp | ~`CU_BACKEND.u_dispatch.u_ctrl.rs_ready));
  wire st_vrf_lsu = mapped &&
      ((cncu_vec_blocked && (int'(u_vec_bridge.cur) == int'(owner_c))) ||
       (smem_req_valid[owner_c] && !smem_req_ready[owner_c]) ||
       (vdbus_valid && !vdbus_ready && (vdbus_owner.ctx_slot == 32'(owner_c))));
  wire st_bank = mapped && (u_lsu.breq_valid[owner_c] && !u_lsu.breq_ready[owner_c]);
  wire st_mfe = mapped &&
      ((u_cu_issue.move_offer[owner_c] && !u_cu_issue.ordered) ||
       (cu_input_offer && !cu_input_allow && (hx_ctx == owner_c)) ||
       (cu_desc_valid && !mfe_desc_mux_ready && (cu_desc.ctx_slot == 32'(owner_c))));

  for (genvar v4b = 0; v4b < `NUM_BLK; v4b++) begin : g_v4_probe_blk
    `define V4_BLK `V4_VME.zvtPeArray.peBlkID[v4b].peBlock
    wire [63:0] btag = `V4_BLK.blkCmd.vaInfo.rob_tag;
    wire [`CN_OWNER_ID_WIDTH-1:0] bslot = btag[`CN_OWNER_ID_WIDTH-1:0];
    wire pe_vld = `V4_BLK.blkCmdVld && `V4_BLK.blkCmdRdy;
    wire pe_fl  = `V4_BLK.flush;
    wire pe_cxl = `V4_BLK.ctx_cancel_active_i[bslot];
    wire pe_bf  = (`V4_BLK.blkCmd.vaInfo.fsrcFmt == fpnew_pkg::FP16ALT);
    wire pe_mnz = |`V4_BLK.maskIn;
    wire [cu_r5_slice_pkg::MAC_RECEIPTS-1:0] sb_preload_hit;
    for (genvar v4j = 0; v4j < cu_r5_slice_pkg::MAC_RECEIPTS; v4j++) begin : g_v4_sb
      assign sb_preload_hit[v4j] =
          `V4_OP.sb_live[v4j] && (`V4_OP.sb_q[v4j].tag == btag) && `V4_OP.sb_q[v4j].preload;
    end
    wire pe_pre = |sb_preload_hit;
    always_comb begin
      cncu_v4_pe_group[v4p][v4b] = 1'b0;
      cncu_v4_pe_ggen[v4p][v4b]  = 32'd0;
      cncu_v4_pe_block[v4p][v4b] = 6'd0;
      for (int v4j = 0; v4j < cu_r5_slice_pkg::MAC_RECEIPTS; v4j++) begin
        if (sb_preload_hit[v4j]) begin
          automatic logic exp_g;
          exp_g = `V4_OP.sb_q[v4j].consumed
                      ? `V4_OP.sb_q[v4j].group_id
                      : (`V4_OP.sb_q[v4j].first_group ^ `V4_OP.sb_q[v4j].fragment.slice_index[0]);
          cncu_v4_pe_group[v4p][v4b] = exp_g;
          cncu_v4_pe_ggen[v4p][v4b]  = `V4_OP.sb_q[v4j].consumed
                                           ? `V4_OP.sb_q[v4j].group_gen
                                           : `V4_OP.group_gen_q[exp_g];
          cncu_v4_pe_block[v4p][v4b] = `V4_OP.sb_q[v4j].fragment.block_id;
        end
      end
    end

    cu_v4_probe_pack u_v4_probe_pack (
      .pe_valid_i(pe_vld),
      .pe_flush_i(pe_fl),
      .pe_cancel_i(pe_cxl),
      .pe_bf16_i(pe_bf),
      .pe_mask_nz_i(pe_mnz),
      .pe_preload_i(pe_pre),
      .st_no_parent_i(st_no_parent),
      .st_missing_row_i(st_missing_row),
      .st_am_seed_i(st_am_seed),
      .st_issue_i(st_issue),
      .st_rs_rob_i(st_rs_rob),
      .st_return_i(st_return),
      .st_vrf_lsu_i(st_vrf_lsu),
      .st_bank_i(st_bank),
      .st_mfe_i(st_mfe),
      .st_credit_i(st_credit),
      .effective_work_o(cncu_v4_pe_eff[v4p][v4b]),
      .source_delivery_preload_o(cncu_v4_pe_preload[v4p][v4b]),
      .source_delivery_vrf_o(cncu_v4_pe_vrf[v4p][v4b]),
      .diag_zero_or_cancel_o(cncu_v4_pe_diag[v4p][v4b]),
      .stall_bits_o(cncu_v4_stall_bits[v4p][v4b]),
      .any_stall_o(cncu_v4_any_stall[v4p][v4b])
    );
    assign cncu_v4_pe_raw_mask[v4p][v4b] = pe_vld ? `V4_BLK.maskIn : 64'd0;
    assign cncu_v4_pe_eff_lanes[v4p][v4b] = cncu_v4_pe_eff[v4p][v4b] ?
        ($countones(`V4_BLK.maskIn) / (`HWORD_WIDTH / `BYTE_WIDTH)) : 32'd0;
    `undef V4_BLK
  end

`ifdef CN_CU_MULTI
  `undef V4_ZVT
`endif
  `undef V4_VME
  `undef V4_OP
end
`endif
`undef CU_BACKEND
`undef CU_LED
