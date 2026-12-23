// Execution-provider pins. END drains prior work; lease release tracks only this owner's VME.
  localparam int CU_PAIR_W=CU_INSTANCES==1 ? 1 : 2;
  assign cu_hw_tiles_o32=1; assign cu_hw_contexts_o32=CONTEXT_COUNT;
  wire cu_phys_query=(lc_ctx_program_slot[hx_ctx*64+:64]==64'(SLOT_BYTES));
  logic [13:0][63:0] cu_action;
  logic [2:0][63:0] cu_binding;
  logic [31:0] cu_input_events,cu_output_events;
  logic [5:0] cu_chain_ordinal;
  logic cu_action_valid;
  logic [PROG_SLOTS-1:0][CU_PAIR_W-1:0] cu_slot_pairs;
  logic [CONTEXT_COUNT-1:0][CU_PAIR_W-1:0] cu_task_pairs;
`ifdef CN_CU_R5_EXEC
  logic [7:0][63:0] cu_operation;
  logic [7:0][63:0] cu_op_rows[PROG_SLOTS][32];
  logic [5:0] cu_phase_ordinal;
  logic [CONTEXT_COUNT-1:0] cu_r5_open,cu_r5_drained;
  logic [CONTEXT_COUNT-1:0][9:0] cu_r5_active;
  logic [CONTEXT_COUNT-1:0][5:0] cu_r5_parent;
  logic [1:0][5:0] cu_granted_phase;
  logic [1:0][3:0] cu_parent_route;
  logic [1:0][31:0] cu_parent_txn;
  logic [1:0][9:0][63:0] cu_incarnation;
  logic [1:0][3:0][31:0] cu_mac_slice;
  logic [1:0][3:0][4:0] cu_mac_row;
  logic [1:0][3:0][5:0] cu_mac_rows;
  logic [1:0][3:0] cu_mac_pair;
  cu_r5_slice_pkg::source_t cu_source_slots[PROG_SLOTS][10];
  cu_r5_slice_pkg::source_t cu_sources[2][10];
`ifndef CN_CU_MULTI
  logic [PROG_SLOTS-1:0] cu_stream_slots;
  logic cu_input_allow,cu_input_offer;
`endif
  logic [CONTEXT_COUNT-1:0][3:0] cu_r5_fault;
  assign cu_r5_reject=cu_r5_fault[0] | cu_r5_fault[1];
  logic cu_operation_valid;
`ifdef CN_CU_V4_EXEC
  logic [23:0][63:0] cu_chain;
  logic [PROG_SLOTS-1:0] cu_table_complete,cu_table_struct_ok,cu_table_unwired;
  logic [CONTEXT_COUNT-1:0] cu_v4_slot_supported;
  cu_v4_slice_pkg::v4_source_lock_t cu_v4_source_lock_slots[PROG_SLOTS][32];
  cu_v4_slice_pkg::v4_source_lock_t cu_v4_source_locks[2][32];
  cu_v4_slice_pkg::v4_chain_bind_t  cu_v4_chain_bind_slots[PROG_SLOTS][10];
  cu_v4_slice_pkg::v4_chain_bind_t  cu_v4_chain_binds[2][10];
  logic [CONTEXT_COUNT-1:0] cu_v4_wait_rel_valid, cu_v4_wait_rel_ok, cu_v4_phase_rel;
  event_key_t [CONTEXT_COUNT-1:0] cu_v4_wait_rel_key;
  logic [CONTEXT_COUNT-1:0][31:0] cu_ctx_stack_low, cu_ctx_stack_top;
  logic [PROG_SLOTS-1:0] cu_slot_lu_enable;
  logic [PROG_SLOTS-1:0][5:0] cu_slot_lu_phase;
  logic [PROG_SLOTS-1:0][31:0] cu_slot_lu_wait_mask;
  logic [CONTEXT_COUNT-1:0] cu_v4_lu_enable;
  logic [CONTEXT_COUNT-1:0][5:0] cu_v4_lu_phase;
  logic [CONTEXT_COUNT-1:0][31:0] cu_v4_lu_wait_mask;
`ifdef CN_CU_MULTI
  for (genvar e2_l = 0; e2_l < 4; e2_l++) begin : g_v4_multi_e2_txn
    wire e2_c = vme_e2_ctx[e2_l];
    assign cu_v4_e2_txn[e2_l] = (cu_pending[e2_c] && (|cu_phy_route[4*e2_c +: 4])) ? cu_phy_txn[e2_c] : 32'd0;
  end
  cu_v4_supply_arb #(.INSTANCES(CU_INSTANCES), .DEADBAND(1), .MAX_STREAK(7)) u_cu_arb (
    .clk(clk), .rst_n(rst_n),
    .live_i(cu_live), .cancel_i(cu_fail_stop), .stream_i(cu_stream),
    .phase_id_i(cu_phase_id), .mapping_i(cu_mapping),
    .inst_filled_i(cu_v4_arb_filled), .arb_obs_i(cu_v4_arb_obs),
    .supply_hint_o(cu_v4_arb_hint)
  );
`else
  localparam logic [11:0] CU_CSR_SELECT_N1_FORBIDDEN = 12'h7da;
  logic [CONTEXT_COUNT-1:0] cu_n1_live_lease;
  logic [CONTEXT_COUNT-1:0][1:0] cu_n1_open, cu_n1_closing, cu_n1_drained_banks, cu_n1_drain_started;
  logic [CONTEXT_COUNT-1:0][1:0][5:0] cu_n1_ord;
  logic [CONTEXT_COUNT-1:0][1:0][31:0] cu_n1_txn;
  logic [CONTEXT_COUNT-1:0][3:0] cu_n1_e2_valid, cu_n1_e2_bank, cu_n1_settle_bank;
  logic [CONTEXT_COUNT-1:0][3:0][5:0] cu_n1_e2_chain, cu_n1_settle_chain;
  logic [CONTEXT_COUNT-1:0][3:0][31:0] cu_n1_e2_txn, cu_n1_settle_txn;
  wire [CONTEXT_COUNT-1:0] cu_n1_select_attempt;
  for (genvar c_sel = 0; c_sel < CONTEXT_COUNT; c_sel++) begin : g_n1_sel_attempt
    assign cu_n1_select_attempt[c_sel] = cu_exec_session_i && new_valid &&
        new_ctx == 1'(c_sel) && new_inst[31:20] == CU_CSR_SELECT_N1_FORBIDDEN;
  end
  for (genvar e2_l = 0; e2_l < 4; e2_l++) begin : g_n1_e2_mux
    wire e2_c = vme_e2_ctx[e2_l];
    assign cu_v4_n1_valid[e2_l] = cu_n1_e2_valid[e2_c][e2_l];
    assign cu_v4_n1_bank[e2_l]  = cu_n1_e2_bank[e2_c][e2_l];
    assign cu_v4_n1_txn[32*e2_l +: 32] = cu_n1_e2_txn[e2_c][e2_l];
    assign cu_v4_e2_txn[e2_l] = cu_v4_n1_valid[e2_l] ? cu_v4_n1_txn[32*e2_l +: 32] : 32'd0;
  end
`endif
`else
  logic [18:0][63:0] cu_chain;
`endif
  logic cu_chain_valid;
  logic [31:0] cu_move_offset,cu_move_len;
  logic cu_move_view_ok;
  wire [63:0] cu_move_base=lc_ctx_program_text_base[hx_ctx*64+:64];
  wire [63:0] cu_move_rel=64'(cu_helper_pc)-cu_move_base;
  wire [31:0] cu_move_pc=(new_head && cu_helper_pc[1:0]==2'b00 &&
      64'(cu_helper_pc)>=cu_move_base && cu_move_rel<64'(SLOT_BYTES)) ?
      cu_move_rel[31:0] : 32'hffff_ffff;
  wire [3:0] cu_query_chain=(cu_chain_ordinal[5:4]==2'b00) ? cu_chain_ordinal[3:0] : 4'd15;
`endif
`ifdef CN_CU_MULTI
`ifndef CN_CU_R5_EXEC
  logic [8:0][63:0] cu_operation;
  logic cu_operation_valid;
  logic cu_input_match,cu_input_slot,cu_input_group,cu_input_side;
  logic [5:0] cu_input_block;
`endif
  logic [PROG_SLOTS-1:0] cu_stream_slots;
  logic cu_input_allow,cu_input_offer;
  logic [3:0] cu_matrix_settle;
  for(genvar l=0;l<4;l++) begin : g_cu_settle
    assign cu_matrix_settle[l]=vs_valid[l] && vs_op_class[l*4+:4] inside
        {vme_policy_pkg::VME_OP_TILE_SEED,vme_policy_pkg::VME_OP_TILE_MAC,vme_policy_pkg::VME_OP_TILE_DRAIN_MV};
  end
`endif
  cu_exec_tables #(.SLOTS(PROG_SLOTS),.SLOT_BYTES(SLOT_BYTES),.INSTANCES(CU_INSTANCES)) u_cu_tables(
    .clk,.rst_n,.exec_i(cu_exec_session_i),.setup_fire_i(setup_valid_i && setup_ready_o),
    .setup_pid_i(setup_program_id_i64),.setup_ver_i(setup_version_i64),.setup_epoch_i(setup_program_epoch_i64),
    .setup_addr_i(setup_slot_i64),.setup_hash_i(setup_package_hash_i256),.valid_i(cu_table_valid_i),
    .ready_o(cu_table_ready_o),.slot_i(cu_table_slot_i),.index_i(cu_table_index_i),.count_i(cu_table_count_i),
    .word_i(cu_table_word_i64),.resident_i(is_resident),.ready_i(is_ready),.ident_valid_i(ident_valid & is_slot_valid),
    .pid_i(ident_pid),.ver_i(ident_ver),.epoch_i(ident_epoch),.addr_i(ident_addr),.hash_i(ident_hash),
    .active_o(cu_active_cam),.fault_o(cu_table_fault),.query_slot_i(cu_phys_query),.query_action_i(nx_instr[19:15]),
`ifdef CN_CU_R5_EXEC
    .stack_low_o(cu_stack_lows),.operations_o(cu_op_counts),.views_o(cu_view_counts),.chains_o(cu_chain_counts),
    .operation_o(cu_operation),.operation_valid_o(cu_operation_valid),
    .operations(cu_op_rows),.phase_ordinal_o(cu_phase_ordinal),
    .query_view_i(5'd0),.view_o(),.view_valid_o(),
    .query_chain_i(cu_query_chain),.chain_o(cu_chain),.chain_valid_o(cu_chain_valid),
`ifdef CN_CU_V4_EXEC
    .reset_invalidate_i(ep_invalidate_fire),.reset_inv_slot_i(is_reset_inv_slot),
    .last_use_enable_o(cu_slot_lu_enable),.last_use_phase_o(cu_slot_lu_phase),
    .source_lock_counts_o(),.last_use_wait_mask_o(cu_slot_lu_wait_mask),
    .source_locks_o(cu_v4_source_lock_slots),.chain_binds_o(cu_v4_chain_bind_slots),
    .table_complete_o(cu_table_complete),.table_struct_ok_o(cu_table_struct_ok),
    .table_unwired_o(cu_table_unwired),
`endif
    .supported_o(cu_slot_supported),
    .move_inbound_i(cu_request_action[0][0]),.move_offset_i(cu_move_offset),.move_len_i(cu_move_len),
    .move_pc_i(cu_move_pc),.move_view_ok_o(cu_move_view_ok),
    .sources_o(cu_source_slots),.stream_o(cu_stream_slots),
`elsif CN_CU_MULTI
    .operation_o(cu_operation),.operation_valid_o(cu_operation_valid),
    .stream_o(cu_stream_slots),.input_match_o(cu_input_match),.input_slot_o(cu_input_slot),
    .input_group_o(cu_input_group),.input_side_o(cu_input_side),.input_block_o(cu_input_block),
`endif
    .action_o(cu_action),.binding_o(cu_binding),.action_valid_o(cu_action_valid),.frame_o(cu_frame_bytes),
    .stack_top_o(cu_stack_tops),.bindings_o(cu_binding_counts),.actions_o(),.pairs_o(cu_slot_pairs),
    .inbound_events_o(cu_input_events),.outbound_events_o(cu_output_events),.chain_ordinal_o(cu_chain_ordinal));
  logic [CONTEXT_COUNT-1:0][63:0] cu_epoch_full;
  logic [CONTEXT_COUNT-1:0][5:0] cu_desc_counts;
  // The first fault remains sticky until recovery. Transfer its abort
  // exactly once even if FAULT_REPORT is backpressured for many cycles.
  always_ff @(posedge clk) begin
    if (!rst_n || !flt_rec_valid || (fc_fault_ack && fc_fault_ack_tile==TILE_ID && flt_clear_ready))
      cu_abort_sent <= 1'b0;
    else if (cu_abort_ready) cu_abort_sent <= 1'b1;
  end
`ifdef CN_CU_R5_EXEC
  wire cu_frame_gen_test=cu_exec_session_i && cu_bad_generation_i && cu_test_value_i==32'd1;
`endif
  for(genvar c=0;c<CONTEXT_COUNT;c++) begin : g_cu_eligible
    wire [PROG_SLOT_W-1:0] cam=lc_ctx_slot[c];
    wire [447:0] identity=ep_launch_program_flat[c*448+:448];
    wire same_slot=lc_ctx_slot_valid[c] && ident_valid[cam] && is_slot_valid[cam] &&
      ident_pid[cam*64+:64]==identity[0+:64] && ident_ver[cam*64+:64]==identity[64+:64] &&
      ident_hash[cam*256+:256]==identity[128+:256] && ident_epoch[cam*64+:64]==identity[384+:64] &&
      ident_addr[cam*64+:64]==lc_ctx_program_slot[c*64+:64]
`ifdef CN_CU_R5_EXEC
      && (lc_ctx_program_slot[c*64+:64]==64'd0 || lc_ctx_program_slot[c*64+:64]==64'(SLOT_BYTES))
`endif
      ;
    wire phys=lc_ctx_program_slot[c*64+:64]==64'(SLOT_BYTES);
    assign cu_task_pairs[c]=cu_slot_pairs[phys];
`ifdef CN_CU_MULTI
`ifndef CN_CU_R5_EXEC
    assign cu_stream[c]=cu_live[c] && cu_stream_slots[phys];
    assign cu_operands_closed[c]=!cu_half_busy[c] &&
        !(|(cu_operand_busy & (cu_mapping[c][0] | cu_mapping[c][1])));
`endif
    wire [32:0] next_late={1'b0,cu_late_count[c]}+33'(cu_late_delta[c]);
    always_ff @(posedge clk) begin
      if (!rst_n) cu_late_count[c]<='0;
      else cu_late_count[c]<=next_late[32] ? '1 : next_late[31:0];
    end
`else
    assign cu_owner_idle[c]=!zvt_busy;
`ifdef CN_CU_V4_EXEC
    wire [32:0] next_late={1'b0,cu_late_count[c]}+33'(cu_late_delta[c]);
    always_ff @(posedge clk) begin
      if (!rst_n) cu_late_count[c]<='0;
      else cu_late_count[c]<=next_late[32] ? '1 : next_late[31:0];
    end
`endif
`ifndef CN_CU_R5_EXEC
    assign cu_operands_closed[c]=1'b1;
`endif
`endif
    // The registered first fault freezes the matching owner before the
    // endpoint consumes its abort. A canceled waiter still owes its credits.
    assign cu_fail_stop[c]=ep_ctx_cancelled[c] || (cu_exec_session_i && ep_ctx_accepted[c] &&
        flt_rec_valid && (flt_rec.severity==2 || flt_rec.owner==ep_ctx_owner[c]));
    always_ff @(posedge clk) begin
`ifdef CN_CU_R5_EXEC
      if (!rst_n || !ep_ctx_accepted[c] || core_entry_start_valid[c] || entry_start_gated_w[c]) cu_stop_seen[c]<=0;
`else
      if (!rst_n || !ep_ctx_accepted[c] || core_entry_start_valid[c]) cu_stop_seen[c]<=0;
`endif
      else if (core_task_retired[c] && ep_ctx_owner[c].ctx.ctx_generation==64'(core_per_ctx_gen[c*16+:16]))
        cu_stop_seen[c]<=1;
    end
    assign cu_end_drained[c]=core_backend_drained[c] && vec_drain[c] &&
                             !vec_outstanding[c] && lsu_outstanding[c]==0;
    cu_owner_gate u_close(
      .mfe_busy_i(cu_ledger_mfe[c]),.lsu_busy_i(lsu_outstanding[c]!=0),
      .vec_busy_i(!vec_drain[c] || vec_outstanding[c]),
      .engine_busy_i(!cu_engine_closed[c] || !cu_owner_idle[c]),
      .operand_busy_i(!cu_operands_closed[c]),.ledger_busy_i(cu_outstanding[c]),
      .w6_busy_i(cu_w6_live[c] || ev_armed[c]),.endpoint_busy_i(cu_old_terminal[c]),
      .backend_busy_i(!core_backend_drained[c]),.cancel_i(cu_fail_stop[c]),
      .stop_i(cu_stop_seen[c]),.visible_i(final_store_visible_q[c]),
      .late_closed_o(cu_late_closed[c]),.drained_o(cu_drained[c]),
      .finish_o(cu_finish_ok[c]),.reuse_o(cu_reuse_ok[c]));
    assign cu_epoch_full[c]=identity[384+:64];
    assign cu_desc_counts[c]=6'(ep_launch_count[c*64+:64]);
    assign cu_cancel_ctx[c]=ep_ctx_owner[c].ctx;
`ifdef CN_CU_R5_EXEC
    for(genvar b=0;b<10;b++) assign cu_sources[c][b]=cu_source_slots[phys][b];
`ifdef CN_CU_V4_EXEC
    for(genvar sl=0;sl<32;sl++) assign cu_v4_source_locks[c][sl]=cu_v4_source_lock_slots[phys][sl];
    for(genvar cb=0;cb<10;cb++) begin : g_v4_cb_bind
      assign cu_v4_chain_binds[c][cb]=cu_v4_chain_bind_slots[phys][cb];
      assign cu_v4_first_group[c][cb]=cu_v4_chain_bind_slots[phys][cb].first_group;
    end
    assign cu_ctx_stack_low[c]=cu_stack_lows[phys];
    assign cu_ctx_stack_top[c]=cu_stack_tops[phys];
    assign cu_v4_chain_operand_busy[c]=cu_v4_ing_chain_busy[c] | cu_v4_store_chain_busy[c];
    assign cu_v4_lu_enable[c]=cu_slot_lu_enable[phys];
    assign cu_v4_lu_phase[c]=cu_slot_lu_phase[phys];
    assign cu_v4_lu_wait_mask[c]=cu_slot_lu_wait_mask[phys];
    assign cu_v4_lsu_outstanding[c]=lsu_outstanding[c];
`endif
    assign cu_stream[c]=cu_live[c] && cu_stream_slots[phys];
    assign cu_operands_closed[c]=!cu_half_busy[c] &&
        !(|(cu_reply.busy & (cu_mapping[c][0] | cu_mapping[c][1])));
    // Frame-generation mismatch test hook: XOR bit 63 of actual ep_place_ctx_gen
    // while still requiring the true match, so this control can only remove eligibility.
    wire [63:0] place_ctx_gen_obs=ep_place_ctx_gen[c*64+:64] ^ {cu_frame_gen_test,63'd0};
    wire frame_gen_match=(ep_place_ctx_gen[c*64+:64]==ep_ctx_owner[c].ctx.ctx_generation) &&
                         (place_ctx_gen_obs==ep_ctx_owner[c].ctx.ctx_generation) &&
                         (ep_ctx_owner[c].ctx.tile_id==TILE_ID) &&
                         (ep_ctx_owner[c].ctx.ctx_slot==64'(c));
    wire w1_ticket_ready=ep_ctx_final[c] && ep_ctx_accepted[c] && ep_launch_closed[c] &&
                         !ep_ctx_cancelled[c] && lc_setup_ready[c] && ep_place_valid[c];
    wire bindings_ready=(cu_binding_counts[phys]!=6'd0) &&
                        (ep_launch_count[c*64+:64]==64'(cu_binding_counts[phys])) &&
                        (cu_view_counts[phys]!=6'd0) &&
                        ((cu_task_pairs[c]!='0)==(cu_chain_counts[phys]!=4'd0)) &&
                        ((cu_task_pairs[c]!='0)==(cu_op_counts[phys]!=6'd0));
    wire sp_bounds_ok=(cu_frame_bytes[phys]!=32'd0) &&
                      (64'(cu_frame_bytes[phys])==ep_place_reserved[c*64+:64]) &&
                      (cu_stack_lows[phys]<=cu_stack_tops[phys]) &&
                      (cu_stack_tops[phys]<=cu_frame_bytes[phys]) &&
                      (cu_stack_tops[phys][3:0]==4'd0) &&
                      !(cu_stack_lows[phys]==cu_stack_tops[phys] && cu_stack_tops[phys]!=32'd0);
    // W1 installs one scalar/vector window and the matching MFE placement.
    // CPU addresses are comparable only within that entry's full owner.
    assign cu_frame_valid[c]=w1_ticket_ready && frame_gen_match && sp_bounds_ok &&
        saved_owner_valid[c] && saved_owner_gen[c]==core_per_ctx_gen[c*16+:16] &&
        64'(saved_owner_gen[c])==ep_place_ctx_gen[c*64+:64] &&
        saved_exec_epoch[c]==identity[384+:64] &&
        saved_lg[c]==ep_ctx_owner[c].task_key.launch_generation &&
        saved_rlg[c]==ep_ctx_owner[c].task_key.root_launch_generation &&
        saved_do[c]==ep_ctx_owner[c].task_key.dispatch_ordinal &&
        saved_tid[c]==ep_ctx_owner[c].task_key.task_id &&
        saved_ch[c]==ep_ctx_owner[c].task_key.context_handle;
`ifdef CN_CU_V4_EXEC
    cu_v4_entry_gate gate(.exec_session_i(cu_exec_session_i),.transport_only_i(1'b0),
      .invalidate_i(cu_fail_stop[c] || !rst_n),.legacy_eligible_i(!lc_ctx_native_vme[c] || mv_inputs_ready[c]),
      .slot_identity_match_i(same_slot),.table_complete_i(cu_table_complete[phys]),
      .table_struct_ok_i(cu_table_struct_ok[phys]),.unwired_cap_i(cu_table_unwired[phys]),
      .program_ready_i(is_ready[cam] && is_resident[cam]),.w1_ticket_ready_i(w1_ticket_ready),
      .frame_gen_match_i(frame_gen_match),.bindings_sp_ok_i(bindings_ready && sp_bounds_ok),
      .slot_supported_o(cu_v4_slot_supported[c]),.cu_entry_o(cu_live[c]),
      .legacy_entry_o(cu_legacy_eligible[c]));
`else
    cu_entry_class_gate gate(.exec_session_i(cu_exec_session_i),.transport_only_i(1'b0),
      .invalidate_i(cu_fail_stop[c] || !rst_n),.legacy_eligible_i(!lc_ctx_native_vme[c] || mv_inputs_ready[c]),
      .slot_identity_match_i(same_slot),.slot_tables_live_i(cu_active_cam[cam] && cu_slot_supported[phys]),
      .program_ready_i(is_ready[cam] && is_resident[cam]),
      .task_setup_ready_i(w1_ticket_ready && frame_gen_match && bindings_ready && sp_bounds_ok),
      .cu_entry_o(cu_live[c]),.legacy_entry_o(cu_legacy_eligible[c]));
`endif
    // The physical table is selected by this admitted Context, not the helper head
    // or a CAM number. E2 data and settlement use their original lane identities.
    wire [7:0][63:0] ops[32];
    for(genvar j=0;j<32;j++) assign ops[j]=cu_op_rows[phys][j];
`ifdef CN_CU_MULTI
    wire [4:0] selected_row=cu_selected_row[c];
`else
    wire [4:0] selected_row='0;
`endif
    cu_r5_parent_check #(.MULTI(CU_INSTANCES>1)
`ifdef CN_CU_V4_EXEC
      ,.V4_N1(CU_INSTANCES==1)
`endif
    ) u_parent_check(
      .clk,.rst_n,.live_i(cu_live[c]),.entry_i(core_entry_start_valid[c]),
      .generation_i(core_per_ctx_gen[16*c+:16]),.text_base_i(lc_ctx_program_text_base[c*64+:64]),
      .count_i(cu_op_counts[phys]),.operations_i(ops),.active_i(cu_r5_active[c]),
      .open_i(cu_r5_open[c]),.open_chain_i(cu_chain_ordinal),.parent_i(cu_r5_parent[c]),
`ifdef CN_CU_V4_EXEC
      .shape_i(cu_chain[18:0]),.selected_i(selected_row),
`ifdef CN_CU_MULTI
      .n1_live_lease_i(1'b0),.n1_select_attempt_i(1'b0),
      .n1_open_i(2'b00),.n1_closing_i(2'b00),.n1_ord_i('0),.n1_txn_i('0),
      .n1_e2_valid_o(),.n1_e2_bank_o(),.n1_e2_chain_o(),.n1_e2_txn_o(),
      .n1_settle_bank_o(),.n1_settle_chain_o(),.n1_settle_txn_o(),.drained_banks_o(),
      .drain_started_banks_o(),
`else
      .n1_live_lease_i(cu_n1_live_lease[c]),.n1_select_attempt_i(cu_n1_select_attempt[c]),
      .n1_open_i(cu_n1_open[c]),.n1_closing_i(cu_n1_closing[c]),
      .n1_ord_i(cu_n1_ord[c]),.n1_txn_i(cu_n1_txn[c]),
      .n1_e2_valid_o(cu_n1_e2_valid[c]),.n1_e2_bank_o(cu_n1_e2_bank[c]),
      .n1_e2_chain_o(cu_n1_e2_chain[c]),.n1_e2_txn_o(cu_n1_e2_txn[c]),
      .n1_settle_bank_o(cu_n1_settle_bank[c]),.n1_settle_chain_o(cu_n1_settle_chain[c]),
      .n1_settle_txn_o(cu_n1_settle_txn[c]),.drained_banks_o(cu_n1_drained_banks[c]),
      .drain_started_banks_o(cu_n1_drain_started[c]),
`endif
`else
      .shape_i(cu_chain),.selected_i(selected_row),
`endif
      .accept_i(vme_e2_valid & vme_e2_is_tile & ~(vme_e2_ctx ^ {4{1'(c)}})),
      .valid_i(vs_valid & ~(vs_ctx ^ {4{1'(c)}})),.fire_i(vs_fire),
      .tn_i(vs_is_tn),.prev_vl_i(vs_prev_vl_nz),.accept_tag_i(vme_e2_tag_flat),.tag_i(vs_robtag),
      .accept_pc_i(cu_phy_e2_pc),.pc_i(vs_pc),.mtype_i(vs_mtype),.vtype_i(vs_vtype),.drain_i(cu_phy_drain_row),
      .accept_step_i(vme_e2_op_class),.step_i(vs_op_class),.tile_i(vs_tile_idx),.vl_i(cu_r5_vl),
      .slice_o(cu_mac_slice[c]),.first_row_o(cu_mac_row[c]),.rows_o(cu_mac_rows[c]),.paired_o(cu_mac_pair[c]),
      .reject_o(cu_r5_fault[c]),.drained_o(cu_r5_drained[c]));
`else
    cu_entry_class_gate gate(.exec_session_i(cu_exec_session_i),.transport_only_i(1'b0),
      .invalidate_i(cu_fail_stop[c] || !rst_n),.legacy_eligible_i(!lc_ctx_native_vme[c] || mv_inputs_ready[c]),
      .slot_identity_match_i(same_slot),.slot_tables_live_i(cu_active_cam[cam]),.program_ready_i(is_ready[cam] && is_resident[cam]),
      .task_setup_ready_i(lc_setup_ready[c] && ep_place_valid[c] && ep_ctx_accepted[c] &&
        cu_frame_bytes[phys]==ep_place_reserved[c*64+:64] && cu_stack_tops[phys]<=cu_frame_bytes[phys] &&
        (cu_stack_tops[phys][3:0]==0) && ep_place_ctx_gen[c*64+:64]==ep_ctx_owner[c].ctx.ctx_generation),
      .cu_entry_o(cu_live[c]),.legacy_entry_o(cu_legacy_eligible[c]));
`endif
  end
  // Negative controls perturb the caller side only. No changes to the
  // authenticated table, authority, readiness or the checker's verdict.
  wire cu_selected=nx_instr[19:15]==cu_test_action_i && u_cu_issue.submit;
`ifdef CN_CU_R5_EXEC
  wire [15:0] cu_request_gen=nx_owner_ctx_gen ^ 16'(cu_selected && cu_bad_generation_i && cu_test_value_i!=32'd1);
`else
  wire [15:0] cu_request_gen=nx_owner_ctx_gen ^ 16'(cu_selected && cu_bad_generation_i);
`endif
  wire [31:0] cu_request_rs=|(u_cu_issue.field[2:0] & cu_bad_param_i) ? cu_test_value_i : nx_rs1;
  logic [13:0][63:0] cu_request_action;
  always_comb begin
    cu_request_action=cu_action;
    if(cu_selected && cu_bad_direction_i) begin
      cu_request_action[0]=0;
      cu_request_action[1]=1;
    end
  end
`ifdef CN_CU_R5_EXEC
  // W4 accepts one aligned bus request at a time. The PC, owner and
  // requested byte enables are valid at that handshake, not at retirement.
  wire cu_vslot=cu_vctx[0];
`ifdef CN_CU_V4_EXEC
  // Under V4 verification read-launch hold, tie req_fire_i to the exact
  // accepted vec_valid && vec_ready handshake so ingress never double-samples.
  wire cu_read_request=cu_vheld && !cu_vwrite && vec_valid[cu_vslot] && vec_ready[cu_vslot];
`else
  // Both request holds apply only to stores. For reads, B_LAUNCH and
  // W4 ready are the exact handshake, independent of the store gate.
  wire cu_read_request=cu_vheld && !cu_vwrite && cu_bridge_valid[cu_vslot] && vec_ready[cu_vslot];
`endif
  wire cu_line_valid=cu_vheld && !cu_vwrite && !cu_hold_rsp &&
                     vec_rsp_valid[cu_vslot] && cu_bridge_ready[cu_vslot];
  wire cu_line_match=cu_vctx<CONTEXT_COUNT && vec_rsp[cu_vslot].owner==cu_vec_owner &&
                     vec_rsp[cu_vslot].final_state==c031_lsu_pkg::COMPLETED;
  wire cu_input_accept=cu_desc_valid && mfe_desc_mux_ready && cu_input_offer && cu_stream[hx_ctx];
  wire [31:0] cu_input_base=core_launch_a0_data+cu_desc.local_offset;
`ifdef CN_CU_V4_EXEC
  wire cu_any_in_accept=cu_desc_valid && mfe_desc_mux_ready && cu_input_offer;
  cu_v4_operand_ingress u_cu_ingress(
    .clk,.rst_n,.live_i(cu_live),.entry_i(core_entry_start_valid),.cancel_i(cu_fail_stop),
    .stream_i(cu_stream),.generation_i(core_per_ctx_gen),.phase_i(cu_phase_id),
    .phase_ordinal_i(cu_granted_phase),.mapping_i(cu_mapping),.sources_i(cu_sources),
    .locks_i(cu_v4_source_locks),.chain_binds_i(cu_v4_chain_binds),
    .incarnation_i(cu_incarnation),.frame_base_i(core_launch_a0_data),.text_base_i(lc_ctx_program_text_base),
    .frame_valid_i(cu_frame_valid),.frame_gen_i(ep_place_arena_gen),.frame_size_i(ep_place_reserved),
    .store_valid_i(cu_store_valid),.store_gen_i(cu_store_gen),.store_addr_i(cu_store_addr),
    .store_mask_i(cu_store_mask),.store_seq_i(cu_v4_store_seq),.store_hold_o(cu_store_hold),
    .s_vis_valid_i(cu_v4_s_vis_valid),.s_vis_gen_i(cu_v4_s_vis_gen),.s_vis_pc_i(cu_v4_s_vis_pc),
    .s_vis_addr_i(cu_v4_s_vis_addr),.s_vis_bc_i(cu_v4_s_vis_bc),
    .v_vis_valid_i(cu_v4_v_vis_valid),.v_vis_gen_i(cu_v4_v_vis_gen),.v_vis_pc_i(cu_v4_v_vis_pc),
    .v_vis_addr_i(cu_v4_v_vis_addr),.v_vis_mask_i(cu_v4_v_vis_mask),
    .offer_i(cu_input_offer && cu_stream[hx_ctx]),.accepted_i(cu_input_accept),
    .any_in_accept_i(cu_any_in_accept),.ctx_i(hx_ctx),
    .move_action_i(nx_instr[19:15]),.move_key_i(cu_alloc_key),
    .move_pc_i(cu_move_pc),
    .move_txn_i(cu_desc.txn_id),.base_i(cu_input_base),.length_i(cu_desc.bytes),.event_i(cu_action[12][4:0]),
    .consumed_i(cu_consumed),
    .wait_rel_valid_i(cu_v4_wait_rel_valid),.wait_rel_ok_i(cu_v4_wait_rel_ok),
    .phase_rel_i(cu_v4_phase_rel),.wait_rel_key_i(cu_v4_wait_rel_key),
    .allow_o(cu_input_allow),
    .req_fire_i(cu_read_request),.req_ctx_i(cu_vslot),.req_gen_i(cu_vec_owner.ctx_generation),
    .req_addr_i(cu_vaddr),.req_pc_i(vec_req[cu_vslot].pc),.req_mask_i(vec_req[cu_vslot].wmask),
    .req_seq_i(cu_vec_owner.owner_op_seq),.req_sub_i(cu_vec_owner.subop_id),
    .rsp_valid_i(cu_line_valid),.rsp_ctx_i(vec_rsp[cu_vslot].owner.ctx_slot==cu_vctx ? cu_vslot : !cu_vslot),
    .rsp_match_i(cu_line_match),
    .rsp_gen_i(vec_rsp[cu_vslot].owner.ctx_generation),.rsp_seq_i(vec_rsp[cu_vslot].owner.owner_op_seq),
    .rsp_mask_i(vec_rsp[cu_vslot].bmask),.rsp_sub_i(vec_rsp[cu_vslot].owner.subop_id),
    .rsp_data_i(vec_rsp[cu_vslot].data),.stall_o(cu_fill_stall),.fault_o(cu_fill_fault),
    .busy_o(cu_half_busy),.chain_busy_o(cu_v4_ing_chain_busy),
    .fill_o(cu_supply.fill),.fill_ready_i(cu_reply.ready));
`else
  cu_r5_operand_ingress u_cu_ingress(
    .clk,.rst_n,.live_i(cu_live),.entry_i(core_entry_start_valid),.cancel_i(cu_fail_stop),
    .stream_i(cu_stream),.generation_i(core_per_ctx_gen),.phase_i(cu_phase_id),
    .phase_ordinal_i(cu_granted_phase),.mapping_i(cu_mapping),.sources_i(cu_sources),
    .incarnation_i(cu_incarnation),.frame_base_i(core_launch_a0_data),.text_base_i(lc_ctx_program_text_base),
    .frame_valid_i(cu_frame_valid),.frame_gen_i(ep_place_arena_gen),.frame_size_i(ep_place_reserved),
    .store_valid_i(cu_store_valid),.store_gen_i(cu_store_gen),.store_addr_i(cu_store_addr),
    .store_mask_i(cu_store_mask),.store_hold_o(cu_store_hold),
    .offer_i(cu_input_offer && cu_stream[hx_ctx]),.accepted_i(cu_input_accept),.ctx_i(hx_ctx),
    .move_pc_i(cu_move_pc),
    .move_txn_i(cu_desc.txn_id),.base_i(cu_input_base),.length_i(cu_desc.bytes),.event_i(cu_action[12][4:0]),
    .consumed_i(cu_consumed),.allow_o(cu_input_allow),
    .req_fire_i(cu_read_request),.req_ctx_i(cu_vslot),.req_gen_i(cu_vec_owner.ctx_generation),
    .req_addr_i(cu_vaddr),.req_pc_i(vec_req[cu_vslot].pc),.req_mask_i(vec_req[cu_vslot].wmask),
    .req_seq_i(cu_vec_owner.owner_op_seq),.req_sub_i(cu_vec_owner.subop_id),
    // A malformed wide slot must not alias the held C2 lane when the
    // terminal is ISOLATED (so the success-only cu_line_match is false).
    .rsp_valid_i(cu_line_valid),.rsp_ctx_i(vec_rsp[cu_vslot].owner.ctx_slot==cu_vctx ? cu_vslot : !cu_vslot),
    .rsp_match_i(cu_line_match),
    .rsp_gen_i(vec_rsp[cu_vslot].owner.ctx_generation),.rsp_seq_i(vec_rsp[cu_vslot].owner.owner_op_seq),
    .rsp_mask_i(vec_rsp[cu_vslot].bmask),.rsp_sub_i(vec_rsp[cu_vslot].owner.subop_id),
    .rsp_data_i(vec_rsp[cu_vslot].data),.stall_o(cu_fill_stall),.fault_o(cu_fill_fault),
    .busy_o(cu_half_busy),.fill_o(cu_supply.fill),.fill_ready_i(cu_reply.ready));
`endif
  wire cu_action_enabled=cu_action_valid;
  assign cu_supply.stream=cu_stream;
  assign cu_supply.cancel=cu_fail_stop;
  assign cu_supply.phase=cu_phase_id;
  // Use this lane's accepted E2 receipt and pre-increment K. The group
  // store retains this transaction, even if the next selector changes.
  for(genvar lane=0;lane<4;lane++) begin : g_supply
    wire c=vs_ctx[lane];
`ifdef CN_CU_MULTI
    wire [5:0] id=cu_r5_parent[c];
    wire [3:0] b=id<10 ? id[3:0] : 4'd0;
    wire eligible=cu_stream[c] && id<10 && cu_r5_active[c][b] &&
        vs_valid[lane] && vs_fire[lane] && !vme_mode_reject[lane] &&
        vs_op_class[4*lane+:4]==vme_policy_pkg::VME_OP_TILE_MAC;
    assign cu_supply.mac[lane].route=eligible ? cu_parent_route[c] : '0;
    assign cu_supply.mac[lane].txn=cu_parent_txn[c];
`else
`ifdef CN_CU_V4_EXEC
    wire [5:0] id=cu_n1_settle_chain[c][lane];
    wire [3:0] b=id<10 ? id[3:0] : 4'd0;
    wire bk=cu_n1_settle_bank[c][lane];
    wire [31:0] txn=cu_n1_settle_txn[c][lane];
    wire bank_live=cu_n1_live_lease[c] && cu_n1_open[c][bk] && !cu_n1_closing[c][bk] &&
                   cu_n1_ord[c][bk]==id && cu_n1_txn[c][bk]==txn;
    wire eligible=cu_stream[c] && bank_live && id<10 && cu_r5_active[c][b] &&
        vs_valid[lane] && vs_fire[lane] && !vme_mode_reject[lane] &&
        vs_op_class[4*lane+:4]==vme_policy_pkg::VME_OP_TILE_MAC;
    assign cu_supply.mac[lane].route=eligible ? 4'b0001 : 4'b0000;
    assign cu_supply.mac[lane].txn=txn;
`else
    wire [5:0] id=cu_r5_parent[c];
    wire [3:0] b=id<10 ? id[3:0] : 4'd0;
    wire eligible=cu_stream[c] && id<10 && cu_r5_active[c][b] &&
        vs_valid[lane] && vs_fire[lane] && !vme_mode_reject[lane] &&
        vs_op_class[4*lane+:4]==vme_policy_pkg::VME_OP_TILE_MAC;
    assign cu_supply.mac[lane].route=eligible ? cu_parent_route[c] : '0;
    assign cu_supply.mac[lane].txn=cu_parent_txn[c];
`endif
`endif
    assign cu_supply.mac[lane].preload=cu_sources[c][b].valid;
    assign cu_supply.mac[lane].tag=vs_robtag[lane];
    assign cu_supply.mac[lane].fragment='{phase:cu_phase_id[c],incarnation:cu_incarnation[c][b],
        slice_index:cu_mac_slice[c][lane],block_id:id,slot:cu_sources[c][b].slot,rows:cu_mac_rows[c][lane]};
    assign cu_supply.mac[lane].row_index=cu_mac_row[c][lane];
    assign cu_supply.mac[lane].tk2=cu_mac_pair[c][lane];
  end
`ifdef CN_CU_MULTI
  assign cu_fill_route=cu_supply.fill.route;
  assign cu_fill_ctx=cu_supply.fill.ctx;
  assign cu_fill_gen=cu_supply.fill.gen;
  assign cu_fill_phase=cu_supply.fill.fragment.phase;
  assign cu_fill_txn=cu_supply.fill.txn;
  assign cu_fill_seq=cu_supply.fill.seq;
  assign cu_fill_block=cu_supply.fill.fragment.block_id;
`ifdef CN_CU_V4_EXEC
  wire [3:0] cu_fill_bidx=(cu_supply.fill.fragment.block_id<6'd10) ?
                          cu_supply.fill.fragment.block_id[3:0] : 4'd0;
  assign cu_fill_group=cu_v4_chain_binds[cu_supply.fill.ctx][cu_fill_bidx].first_group ^
                       cu_supply.fill.fragment.slice_index[0];
`else
  assign cu_fill_group=cu_supply.fill.fragment.slice_index[0];
`endif
  assign cu_fill_side=cu_supply.fill.side;
  assign cu_fill_row=cu_supply.fill.row_index;
  assign cu_fill_data=cu_supply.fill.data;
`endif
`elsif CN_CU_MULTI
  wire cu_input_accept=cu_desc_valid && mfe_desc_mux_ready && cu_input_offer && cu_input_match;
  wire [31:0] cu_input_base=core_launch_a0_data+cu_desc.local_offset;
  wire cu_line_valid=cu_vheld && !cu_vwrite && !cu_hold_rsp &&
                     vec_rsp_valid[cu_vctx[0]] && cu_bridge_ready[cu_vctx[0]];
  wire cu_line_match=cu_vctx<CONTEXT_COUNT && cu_vbytes==32 &&
      vec_rsp[cu_vctx[0]].owner==cu_vec_owner && vec_rsp[cu_vctx[0]].final_state==c031_lsu_pkg::COMPLETED &&
      (&vec_rsp[cu_vctx[0]].bmask);
  cu_operand_ingress u_cu_ingress(
    .clk,.rst_n,.live_i(cu_live),.entry_i(core_entry_start_valid),.cancel_i(cu_fail_stop),
    .stream_i(cu_stream),.generation_i(core_per_ctx_gen),.phase_i(cu_phase_id),.mapping_i(cu_mapping),
    .offer_i(cu_input_offer && cu_input_match),.accepted_i(cu_input_accept),.ctx_i(hx_ctx),
    .slot_i(cu_input_slot),.group_i(cu_input_group),.side_i(cu_input_side),.block_i(cu_input_block),
    .move_txn_i(cu_desc.txn_id),.base_i(cu_input_base),.event_i(cu_action[12][4:0]),
    .consumed_i(cu_consumed),.allow_o(cu_input_allow),
    .vec_valid_i(cu_line_valid),.vec_ctx_i(cu_vctx[0]),.vec_match_i(cu_line_match),
    .vec_gen_i(cu_vec_owner.ctx_generation),.vec_seq_i(cu_vec_owner.owner_op_seq),.vec_addr_i(cu_vaddr),
    .vec_data_i(vec_rsp[cu_vctx[0]].data),.stall_o(cu_fill_stall),.fault_o(cu_fill_fault),.busy_o(cu_half_busy),
    .fill_route_o(cu_fill_route),.fill_ready_i(cu_fill_ready),.fill_ctx_o(cu_fill_ctx),
    .fill_gen_o(cu_fill_gen),.fill_phase_o(cu_fill_phase),.fill_txn_o(cu_fill_txn),.fill_seq_o(cu_fill_seq),
    .fill_block_o(cu_fill_block),.fill_group_o(cu_fill_group),.fill_side_o(cu_fill_side),
    .fill_row_o(cu_fill_row),.fill_data_o(cu_fill_data));
  wire cu_action_enabled=cu_action_valid && (!cu_stream[hx_ctx] || !cu_action[0][0] || cu_input_match);
`else
  wire cu_action_enabled=cu_action_valid;
`endif
  cu_tile_issue #(.C(CONTEXT_COUNT),.D(EP_DESC_SLOTS),.INSTANCES(CU_INSTANCES)) u_cu_issue(
    .clk,.rst_n,.exec_i(cu_exec_session_i),.valid_i(hx_adp_valid && fc_gate_open),.ctx_i(hx_ctx),.inst_i(nx_instr),.rs_i(cu_request_rs),
    .frame_cpu_i(core_launch_a0_data),.current_i(cu_live),.entry_i(core_entry_start_valid),.cancel_i(cu_fail_stop),
    .task_pairs_i(cu_task_pairs),
    .end_drain_i(cu_end_drained),
`ifdef CN_CU_R5_EXEC
    .chain_valid_i(cu_chain_valid),.chain_i(cu_chain),
    .phase_ordinal_i(cu_phase_ordinal),
`ifdef CN_CU_MULTI
    .direct_drained_i(cu_r5_drained),
`else
`ifdef CN_CU_V4_EXEC
    .direct_drained_i(cu_n1_drained_banks),.n1_drain_started_i(cu_n1_drain_started),
    .n1_live_lease_o(cu_n1_live_lease),.n1_open_o(cu_n1_open),
    .n1_closing_o(cu_n1_closing),.n1_ord_o(cu_n1_ord),.n1_txn_o(cu_n1_txn),
    .release_valid_o(cu_v4_n1_rel_valid),.release_txn_o(cu_v4_n1_rel_txn),
`else
    .direct_drained_i(cu_r5_drained),
`endif
`endif
    .open_o(cu_r5_open),.active_chains_o(cu_r5_active),.parent_chain_o(cu_r5_parent),
    .granted_phase_o(cu_granted_phase),.parent_route_o(cu_parent_route),.parent_txn_o(cu_parent_txn),
    .incarnation_o(cu_incarnation),
`ifdef CN_CU_V4_EXEC
    .wait_rel_valid_o(cu_v4_wait_rel_valid),.wait_rel_ok_o(cu_v4_wait_rel_ok),
    .wait_rel_key_o(cu_v4_wait_rel_key),.phase_rel_o(cu_v4_phase_rel),
    .chain_settled_i(cu_v4_chain_settled),.chain_operand_busy_i(cu_v4_chain_operand_busy),
    .stack_low_i(cu_ctx_stack_low),.stack_top_i(cu_ctx_stack_top),
    .s_vis_valid_i(cu_v4_s_vis_valid),.v_vis_valid_i(cu_v4_v_vis_valid),
    .s_vis_gen_i(cu_v4_s_vis_gen),.v_vis_gen_i(cu_v4_v_vis_gen),
    .s_vis_addr_i(cu_v4_s_vis_addr),.v_vis_addr_i(cu_v4_v_vis_addr),.v_vis_mask_i(cu_v4_v_vis_mask),
    .s_vis_bc_i(cu_v4_s_vis_bc),.end_query_txn_o(cu_v4_end_query_txn),
    .last_use_enable_i(cu_v4_lu_enable),.last_use_phase_i(cu_v4_lu_phase),
    .last_use_wait_mask_i(cu_v4_lu_wait_mask),.lsu_outstanding_i(cu_v4_lsu_outstanding),
    .v4_last_use_fire_o(cu_v4_lu_fire),.v4_last_use_locked_o(cu_v4_lu_locked),
    .v4_last_use_phase_gen_o(cu_v4_lu_phase_gen),.v4_last_use_pairs_o(cu_v4_lu_pairs),
`endif
`ifndef CN_CU_MULTI
    .redirect_i(vme_e1_redirect),
    .phase_id_o(cu_phase_id),.mapping_o(cu_mapping),.consumed_o(cu_consumed),
    .input_offer_o(cu_input_offer),.input_allow_i(cu_input_allow),.operands_closed_i(cu_operands_closed),
`endif
    .move_view_ok_i(cu_move_view_ok),.move_offset_o(cu_move_offset),.move_len_o(cu_move_len),
`endif
`ifdef CN_CU_MULTI
    // W2 appends the seventh, immediate-only kind after the six T004 carriers.
    .select_i(new_head && cu_helper_kind==3'd6),.operation_valid_i(cu_operation_valid),.operation_i(cu_operation),
    .select_pc_i(cu_select_pc),.issue_seq_i(nx_owner_op_seq),.text_base_i(lc_ctx_program_text_base),
    .redirect_i(vme_e1_redirect),.busy_i(cu_phy_busy),
    .accept_i(vme_e2_valid & vme_e2_is_tile),.accept_ctx_i(vme_e2_ctx),.accept_tag_i(vme_e2_tag_flat),
    .accept_step_i(vme_e2_op_class),.accept_pc_i(cu_phy_e2_pc),
    .settle_i(cu_matrix_settle),.settle_ctx_i(vs_ctx),.settle_fire_i(vs_fire),.settle_tag_i(vs_robtag),
    .settle_mtype_i(vs_mtype),.settle_vtype_i(vs_vtype),.settle_mt_i(vs_tile_idx),.settle_drain_i(cu_phy_drain_row),
    .route_o(cu_phy_route),.pending_o(cu_pending),.idle_o(cu_owner_idle),.select_fire_o(cu_select_fire),
    .selected_row_o(cu_selected_row),.selected_group_o(cu_selected_group),.reject_o(cu_route_reject),
    .selected_bank_o(cu_phy_bank),.selected_txn_o(cu_phy_txn),
    .selected_block_o(cu_selected_block),.phase_id_o(cu_phase_id),.mapping_o(cu_mapping),
    .consumed_o(cu_consumed),.input_offer_o(cu_input_offer),.input_allow_i(cu_input_allow),
    .operands_closed_i(cu_operands_closed),
    .release_valid_o(cu_release_valid),.release_txn_o(cu_release_txn),
`endif
    .engine_closed_i(cu_engine_closed & cu_owner_idle),
    .owner_i(ep_ctx_owner),.issue_gen_i(cu_request_gen),.program_epoch_i(cu_epoch_full),.frame_gen_i(ep_place_arena_gen),
    .frame_size_i(ep_place_reserved),.action_valid_i(cu_action_enabled),.a(cu_request_action),.bind_cap_i(cu_binding),
    .chain_ordinal_i(cu_chain_ordinal),.input_mask_i(cu_input_events),.output_mask_i(cu_output_events),
    .descs_i(ep_launch_desc_flat),.desc_count_i(cu_desc_counts),.early_live_i(cu_early_live),.early_known_i(cu_early_known),
    .early_start_i(cu_early_start),.early_len_i(cu_early_len),.legacy_fire_i(hx_adp_valid && cu_legacy_ready && !cu_legacy_fault),
    .bridge_live_i({cu_vheld,vdbus_valid}),.bridge_write_i({cu_vwrite,vdbus_write}),
    .bridge_ctx_i({cu_vctx,32'(vdbus_owner.ctx_slot)}),.bridge_addr_i({cu_vaddr,vdbus_addr}),
    .bridge_len_i({cu_vbytes,32'(vdbus_size)}),
    .legacy_pass_o(cu_legacy_pass),.ready_o(cu_issue_ready),.fault_o(cu_issue_fault),.rsp_o(cu_issue_rsp),
    .mfe_valid_o(cu_desc_valid),.mfe_ready_i(mfe_desc_mux_ready),.mfe_o(cu_desc),.term_valid_i(mfe_term_valid),
    .term_i(mfe_term),.term_ready_o(cu_term_ready),.cancel_valid_o(cu_cancel_valid),.cancel_txn_o(cu_cancel_txn),
    .alloc_valid_o(cu_alloc_valid),.alloc_can_i(cu_alloc_can),.alloc_reject_i(ev_alloc_reject),.alloc_key_o(cu_alloc_key),
    .alloc_kind_o(cu_alloc_kind),.comp_valid_o(cu_comp_valid),.comp_o(cu_comp),
    .comp_ready_i(cu_comp_stored),
    .wait_valid_o(cu_wait_valid),.wait_key_o(cu_wait_key),.wait_ready_i(ev_wait_ready),.wait_reject_i(ev_wait_reject),
    .wait_park_i(ev_wait_park),.wait_dok_i(ev_wait_dok),.wait_dfail_i(ev_wait_dfail),
    .armed_i(ev_armed),.wake_ok_i(ev_wake_ok),.wake_fail_i(ev_wake_fail),.outstanding_o(cu_outstanding),
    .mfe_inflight_o(cu_ledger_mfe),
    .chain_active_o(cu_chain_active),.any_protocol_error_o(cu_stale_terminal));
  assign hx_adp_ready=cu_exec_session_i && !cu_legacy_pass ? cu_issue_ready : cu_legacy_ready;
  assign nx_rsp=cu_exec_session_i && !cu_legacy_pass ? cu_issue_rsp : cu_legacy_rsp;
  assign hx_fault=cu_issue_fault || cu_legacy_fault;
  assign hx_fault_code=cu_issue_fault ? 64'(c034_reset_pkg::FC_INVALID_DESCRIPTOR) : cu_legacy_fault_code;
  assign hx_fault_abi=cu_issue_fault ? FAB_OPERAND_DOMAIN : cu_legacy_fault_abi;
  assign hx_fault_csr=cu_issue_fault ? nx_instr[31:20] : cu_legacy_fault_csr;
  assign hx_fault_opseq=cu_issue_fault ? 64'(nx_owner_op_seq) : cu_legacy_fault_opseq;
