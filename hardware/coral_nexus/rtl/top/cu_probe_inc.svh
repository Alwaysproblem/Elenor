// Verification only: all assignments in this include end at public read-only taps.
// The MFE's segment tag is not the descriptor tag. Use the tracker slot selected by
// each handshake, then the immutable ledger owner. Never use the currently issuing Context.
`include "rvv_backend_define.svh"
`define CU_LED u_cu_issue.u_ledger
`define CU_PE u_core.u_core.rvvCore.rvvCoreWrapper.core.backend.vme.zvtPeArray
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
wire cncu_publish /*verilator public_flat*/ = cu_comp_valid && ev_comp_ready[0];
wire [511:0] cncu_pub_owner /*verilator public_flat*/ = `CU_LED.publish_owner_o;
wire [63:0] cncu_pub_slot /*verilator public_flat*/ = cu_comp.key.local_event_id;
wire [63:0] cncu_pub_inc /*verilator public_flat*/ = cu_comp.key.seq;
wire cncu_pub_ok /*verilator public_flat*/ = `CU_LED.publish_ok_o;
wire cncu_phase_fire /*verilator public_flat*/ = u_cu_issue.signal_phase &&
    u_cu_issue.legacy_pass_o && u_cu_issue.legacy_fire_i;
wire [4:0] cncu_phase_index /*verilator public_flat*/ = u_cu_issue.index;
wire [CONTEXT_COUNT-1:0] cncu_entry /*verilator public_flat*/ = core_entry_start_valid;
wire [63:0] cncu_arena [CONTEXT_COUNT] /*verilator public_flat*/;
for (genvar c=0;c<CONTEXT_COUNT;c++) begin : g_cu_probe_placement
  assign cncu_arena[c] = ep_place_arena_gen[c*64+:64];
end
wire cncu_open_phase /*verilator public_flat*/ = |u_cu_issue.grant;
wire cncu_control /*verilator public_flat*/ = cncu_open_phase || |u_cu_issue.consume;
wire [63:0] cncu_grant_id /*verilator public_flat*/ = u_cu_issue.u_group.phase_i[hx_ctx];
wire cncu_grant_mask /*verilator public_flat*/ = u_cu_issue.u_group.instances_o[hx_ctx];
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
wire cncu_vec_rsp /*verilator public_flat*/ = u_vec_bridge.resp_fire;
wire cncu_vec_blocked /*verilator public_flat*/ =
    (cu_hold_req && |cu_bridge_valid) || (cu_hold_rsp && |cu_bridge_ready);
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

// All four PE blocks belong to ONE physical matrix instance. Sample each actual
// input separately: the stripmined blocks need not process the same strip this edge.
wire [511:0] cncu_lease_owner /*verilator public_flat*/ = u_cu_issue.lease_owner;
wire cncu_chain_live /*verilator public_flat*/ = u_cu_issue.lease_busy && u_cu_issue.lease_chain;
wire [63:0] cncu_phase /*verilator public_flat*/ = u_cu_issue.grant_id[u_cu_issue.lease_ctx];
wire cncu_phase_release /*verilator public_flat*/ = |u_cu_issue.phase_release;
wire cncu_settled /*verilator public_flat*/ = u_cu_issue.engine_closed_i[u_cu_issue.lease_ctx];
wire [31:0] cncu_chain_tag /*verilator public_flat*/ = u_cu_issue.chain_tag;
wire [5:0] cncu_chain /*verilator public_flat*/ = u_cu_issue.chain_number;
wire [31:0] cncu_lanes [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_seq [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_slot [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_gen [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_strip [`NUM_BLK] /*verilator public_flat*/;
wire [31:0] cncu_pe_mt [`NUM_BLK] /*verilator public_flat*/;
for (genvar b=0;b<`NUM_BLK;b++) begin : g_cu_probe_mac
  `define CU_BLK `CU_PE.peBlkID[b].peBlock
  wire [`ROB_TAG_WIDTH-1:0] tag = `CU_BLK.blkCmd.vaInfo.rob_tag;
  wire [`CN_OWNER_ID_WIDTH-1:0] slot = tag[`CN_OWNER_ID_WIDTH-1:0];
  // The BF16 mask covers two bytes per valid element. Count effective operand
  // pairs, never padded rows, an offered command under stall, or cancel drains.
  assign cncu_lanes[b] = `CU_BLK.blkCmdVld && `CU_BLK.blkCmdRdy && !`CU_BLK.flush &&
      !`CU_BLK.ctx_cancel_active_i[slot] && `CU_BLK.blkCmd.vaInfo.fsrcFmt == fpnew_pkg::FP16ALT ?
      $countones(`CU_BLK.maskIn)/(`HWORD_WIDTH/`BYTE_WIDTH) : 0;
  assign cncu_pe_seq[b]=tag[`CN_TAG_OP_SEQ_MSB:`CN_TAG_OP_SEQ_LSB];
  assign cncu_pe_slot[b]=32'(slot);
  assign cncu_pe_gen[b]=32'(tag[`CN_TAG_CTX_GEN_MSB:`CN_TAG_CTX_GEN_LSB]);
  assign cncu_pe_strip[b]=32'(`CU_BLK.blkCmd.vaInfo.readMtId);
  assign cncu_pe_mt[b]=32'(`CU_BLK.blkCmd.vaInfo.readMtIdx);
  `undef CU_BLK
end
`undef CU_PE
`undef CU_LED
