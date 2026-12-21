// V4-14 (P1-05 · CU-03, CU-06): Standalone Verilator TB for production
// cu_tile_issue + cu_v4_end_gate + vme_settle_tracker + event_table +
// cu_parent_route (MULTI) / cu_r5_parent_check (V4_N1).
//
// Compiles and passes in BOTH:
//   - CN_CU_MULTI + CN_CU_INSTANCES=4 + CN_CU_R5_EXEC + CN_CU_V4_EXEC
//   - CN_CU_R5_EXEC + CN_CU_V4_EXEC (N=1 dual-AM, no CN_CU_MULTI)
`timescale 1ns/1ps
module tb_cu_v4_end_scope;
  import c033_event_pkg::*;
  import c032_mfe_pkg::*;
  import c040_endpoint_pkg::*;
  import c038_scalar_pkg::*;
  import vme_policy_pkg::*;
  `include "cu_exec_carriers.svh"
  `include "cu_r5_modes.svh"

`ifdef CN_CU_MULTI
  localparam int INST = `CN_CU_INSTANCES;
  localparam int PAIR_W = 2;
`else
  localparam int INST = 1;
  localparam int PAIR_W = 1;
`endif
  localparam int C = 2;
  localparam int D = 32;
  localparam logic [31:0] FRAME_CPU = 32'h0001_0000;
  localparam logic [63:0] FRAME_SZ  = 64'd32768;
  localparam logic [63:0] TEXT_BASE = 64'h0000_1000;
  localparam logic [31:0] FP  = 32'd16417;
  localparam logic [31:0] BF2 = 32'd16450;
  localparam logic [31:0] FVT = 32'd210;
  localparam logic [31:0] BVT = 32'd457;

  logic clk = 1'b0;
  logic rst_n;
  logic exec_i, valid_i, ctx_i;
  logic [31:0] inst_i, rs_i;
  logic [C-1:0] current_i, entry_i, cancel_i, engine_closed_i, end_drain_i;
  logic [C-1:0][PAIR_W-1:0] task_pairs_i;
  logic chain_valid_i;
  logic [23:0][63:0] chain_i;
  logic [5:0] phase_ordinal_i;
  logic [C-1:0] open_o;
  logic [C-1:0][9:0] active_chains_o;
  logic [C-1:0][5:0] parent_chain_o, granted_phase_o;
  logic [C-1:0][3:0] parent_route_o;
  logic [C-1:0][31:0] parent_txn_o;
  logic [C-1:0][9:0][63:0] incarnation_o;
  logic [C-1:0] wait_rel_valid_o, wait_rel_ok_o, phase_rel_o;
  event_key_t [C-1:0] wait_rel_key_o;
  logic [C-1:0] chain_settled;
  logic [C-1:0][9:0] chain_operand_busy_i;
  logic [C-1:0][31:0] stack_low_i, stack_top_i;
  logic [C-1:0] s_vis_valid_i, v_vis_valid_i;
  logic [C-1:0][15:0] s_vis_gen_i, v_vis_gen_i;
  logic [C-1:0][31:0] s_vis_addr_i, v_vis_addr_i, v_vis_mask_i;
  logic [C-1:0][2:0] s_vis_bc_i;
  logic [C-1:0][31:0] end_query_txn;
  logic [C-1:0] redirect_i, operands_closed_i;
  logic [C-1:0][63:0] phase_id_o;
  logic [C-1:0][1:0][3:0] mapping_o;
  logic [C-1:0][31:0] consumed_o;
  logic input_offer_o, release_valid_o;
  logic [31:0] release_txn_o, move_offset_o, move_len_o;

  owner_t [C-1:0] owner_i;
  logic [15:0] issue_gen_i;
  c033_event_pkg::word_t [C-1:0] program_epoch_i, frame_gen_i, frame_size_i;
  logic action_valid_i;
  logic [13:0][63:0] act_i;
  logic [2:0][63:0] bind_cap_i;
  logic [5:0] chain_ordinal_i;
  logic [31:0] input_mask_i, output_mask_i;
  logic [C*D*$bits(launch_desc_t)-1:0] descs_i;
  logic [C-1:0][5:0] desc_count_i;
  logic [2*C-1:0] early_live_i, early_known_i;
  logic [64*C-1:0] early_start_i, early_len_i;
  logic [1:0] bridge_live_i, bridge_write_i;
  logic [1:0][31:0] bridge_ctx_i, bridge_addr_i, bridge_len_i;

  wire legacy_pass_o, ready_o, fault_o;
  wire [2:0] rsp_o;
  wire mfe_valid_o, term_ready_o, cancel_valid_o;
  wire [31:0] cancel_txn_o;
  mfe_desc_t mfe_o;
  logic term_valid_i;
  mfe_terminal_t term_i;

  wire alloc_valid_o, alloc_can_w, alloc_reject_w;
  event_key_t alloc_key_o;
  wire [1:0] alloc_kind_o;
  wire comp_valid_o, comp_stored_w;
  c033_event_pkg::completion_t comp_o;
  wire wait_valid_o, wait_ready_w, wait_reject_w, wait_park_w, wait_dok_w, wait_dfail_w;
  event_key_t wait_key_o;
  wire [C-1:0] ev_armed_w, ev_wake_ok_w, ev_wake_fail_w;
  wire [C-1:0] outstanding_o, chain_active_o, mfe_inflight_o;
  wire any_protocol_error_o;

  // VME E2 / settle signals
  logic [3:0] e2_valid, e2_is_tile, e2_ctx;
  logic [3:0][15:0] e2_gen;
  logic [3:0][63:0] e2_tag;
  logic [3:0][31:0] e2_pc;
  logic [3:0][3:0]  e2_step;
  logic [3:0][31:0] e2_txn_bus;
  logic [3:0] settle_valid, settle_ctx, settle_fire;
  logic [3:0][63:0] settle_tag;
  logic [3:0][31:0] settle_mtype, settle_vtype, settle_drain;
  logic [3:0][3:0]  settle_mt, settle_step;
  logic [3:0][7:0]  settle_vl;
  logic [3:0] settle_tn, settle_prev_vl;

  logic [INST-1:0] comp_vld_st;
  logic [INST-1:0][0:0] comp_ctx_st;
  logic [INST-1:0][15:0] comp_gen_st;
  logic [INST-1:0][63:0] comp_tag_st;
  logic [7:0] rvv_vld_st, rvv_vtmv_st;
  logic [7:0][0:0] rvv_ctx_st;
  logic [7:0][15:0] rvv_gen_st;
  logic [7:0][31:0] rvv_seq_st;
  wire [C-1:0][$clog2(16+1)-1:0] st_outstanding;
  wire st_fault;
  logic [3:0] e2_drain_vec;
  always_comb for (int l = 0; l < 4; l++) e2_drain_vec[l] = (e2_step[l] == VME_OP_TILE_DRAIN_MV);

`ifdef CN_CU_MULTI
  logic select_i, operation_valid_i;
  logic [7:0][63:0] operation_i;
  logic [31:0] select_pc_i, issue_seq_i;
  logic [C-1:0][63:0] text_base_i;
  logic [3:0] busy_i;
  wire [C-1:0][3:0] route_o;
  wire [C-1:0] pending_o, idle_o;
  wire [C-1:0][4:0] selected_row_o;
  wire [C-1:0] selected_group_o, selected_bank_o;
  wire [C-1:0][31:0] selected_txn_o;
  wire [C-1:0][5:0] selected_block_o;
  wire [3:0] reject_o;
  wire select_fire_o;
  logic [C-1:0][INST-1:0] st_route;
  always_comb begin
    for (int c = 0; c < C; c++) st_route[c] = route_o[c][INST-1:0];
    for (int l = 0; l < 4; l++) begin
      automatic int c = int'(e2_ctx[l]);
      e2_txn_bus[l] = (pending_o[c] && (|route_o[c])) ? selected_txn_o[c] : 32'd0;
    end
  end
`else
  logic [C-1:0][1:0] n1_drained_banks, n1_drain_started_banks;
  wire [C-1:0] n1_live_lease;
  wire [C-1:0][1:0] n1_open, n1_closing;
  wire [C-1:0][1:0][5:0] n1_ord;
  wire [C-1:0][1:0][31:0] n1_txn;
  wire [C-1:0][3:0] n1_e2_valid, n1_e2_bank, n1_settle_bank, n1_reject;
  wire [C-1:0][3:0][5:0] n1_e2_chain, n1_settle_chain;
  wire [C-1:0][3:0][31:0] n1_e2_txn, n1_settle_txn;
  logic [7:0][63:0] n1_ops[32];
  logic [5:0] n1_op_count;
  always_comb begin
    for (int l = 0; l < 4; l++) begin
      automatic int c = int'(e2_ctx[l]);
      e2_txn_bus[l] = n1_e2_valid[c][l] ? n1_e2_txn[c][l] : 32'd0;
    end
  end
  for (genvar c = 0; c < C; c++) begin : g_n1_pc
    cu_r5_parent_check #(.MULTI(0), .V4_N1(1), .LANES(4)) u_n1_pc (
      .clk(clk), .rst_n(rst_n), .live_i(current_i[c]), .entry_i(entry_i[c]),
      .generation_i(owner_i[c].ctx.ctx_generation[15:0]), .text_base_i(TEXT_BASE),
      .count_i(n1_op_count), .operations_i(n1_ops), .active_i(active_chains_o[c]),
      .open_i(open_o[c]), .open_chain_i(chain_ordinal_i), .parent_i(parent_chain_o[c]),
      .shape_i(chain_i[18:0]), .selected_i(5'd0),
      .n1_live_lease_i(n1_live_lease[c]), .n1_select_attempt_i(1'b0),
      .n1_open_i(n1_open[c]), .n1_closing_i(n1_closing[c]),
      .n1_ord_i(n1_ord[c]), .n1_txn_i(n1_txn[c]),
      .n1_e2_valid_o(n1_e2_valid[c]), .n1_e2_bank_o(n1_e2_bank[c]),
      .n1_e2_chain_o(n1_e2_chain[c]), .n1_e2_txn_o(n1_e2_txn[c]),
      .n1_settle_bank_o(n1_settle_bank[c]), .n1_settle_chain_o(n1_settle_chain[c]),
      .n1_settle_txn_o(n1_settle_txn[c]), .drained_banks_o(n1_drained_banks[c]),
      .drain_started_banks_o(n1_drain_started_banks[c]),
      .accept_i(e2_valid & e2_is_tile & ~(e2_ctx ^ {4{1'(c)}})),
      .valid_i(settle_valid & ~(settle_ctx ^ {4{1'(c)}})), .fire_i(settle_fire),
      .tn_i(settle_tn), .prev_vl_i(settle_prev_vl),
      .accept_tag_i(e2_tag), .tag_i(settle_tag),
      .accept_pc_i(e2_pc), .pc_i(e2_pc), .mtype_i(settle_mtype), .vtype_i(settle_vtype),
      .drain_i(settle_drain), .accept_step_i(e2_step), .step_i(settle_step),
      .tile_i(settle_mt), .vl_i(settle_vl),
      .reject_o(n1_reject[c]), .slice_o(), .first_row_o(), .rows_o(), .paired_o(), .drained_o()
    );
  end
`endif

  // Real W6 event table
  context_key_t [C-1:0] cu_cancel_ctx;
  always_comb for (int c = 0; c < C; c++) cu_cancel_ctx[c] = owner_i[c].ctx;
  event_table #(
    .CONTEXT_COUNT(C), .FRONTIER(32), .OPERANDS(4), .SOURCES(1),
    .COUNTER_BITS(32), .TILE_ID(64'd0)
  ) u_ev (
    .clk_i(clk), .rst_ni(rst_n),
    .cu_alloc_can_o(alloc_can_w), .cu_cancel_i(cancel_i), .cu_cancel_ctx_i(cu_cancel_ctx),
    .cu_comp_stored_o(comp_stored_w), .cu_comp_refused_o(), .cu_comp_collision_o(),
    .cu_live_events_o(), .wire_comp_refused_o(),
    .alloc_valid_i(alloc_valid_o), .alloc_key_i(alloc_key_o), .alloc_kind_i(alloc_kind_o),
    .alloc_producer_i(CU_ACTION_PRODUCER), .alloc_future_i(64'd1),
    .alloc_ready_o(), .alloc_reject_o(alloc_reject_w),
    .comp_valid_i(comp_valid_o), .comp_i(comp_o), .comp_ready_o(),
    .wait_valid_i(wait_valid_o), .wait_all_i(1'b0),
    .wait_ctx_i(owner_i[ctx_i].ctx), .wait_count_i(64'd1),
    .wait_keys_i({{3*$bits(event_key_t){1'b0}}, wait_key_o}),
    .wait_ready_o(wait_ready_w), .wait_reject_o(wait_reject_w),
    .direct_ok_o(wait_dok_w), .direct_fail_o(wait_dfail_w), .park_o(wait_park_w),
    .armed_o(ev_armed_w), .wake_ok_o(ev_wake_ok_w), .wake_fail_o(ev_wake_fail_w),
    .fault_valid_i(1'b0), .fault_ctx_i('0), .query_key_i('0), .query_o(),
    .counts_o(), .counts_seen_o(), .mark_events_i(1'b0), .mark_count_o(),
    .abandon_events_i(1'b0), .abandon_ready_o(), .live_events_o()
  );

  // Real VME per-op settle tracker with V4-14 per-chain query
  logic [C-1:0][15:0] st_iso_gen;
  always_comb for (int c = 0; c < C; c++) st_iso_gen[c] = owner_i[c].ctx.ctx_generation[15:0];
  logic [3:0][31:0] e2_txn_override;
  logic use_e2_txn_override;
  logic [C-1:0][31:0] query_txn_override;
  logic use_query_txn_override;
  vme_settle_tracker #(
    .CONTEXT_COUNT(C), .ACCEPT_LANES(4), .COMPLETE_LANES(INST),
    .DEPTH(16), .TAG_W(64), .GEN_W(16), .CTX_BITS(1), .RV_RETIRE_LANES(8)
  ) u_settle (
    .clk_i(clk), .rst_ni(rst_n),
    .e2_accept_valid_i(e2_valid), .e2_accept_is_tile_i(e2_is_tile),
    .e2_accept_ctx_i(e2_ctx), .e2_accept_gen_i(e2_gen), .e2_accept_tag_i(e2_tag),
`ifdef CN_CU_MULTI
    .route_i(st_route),
`endif
    .drain_i(e2_drain_vec), .isolate_i('0), .isolate_gen_i(st_iso_gen),
    .isolated_o(), .isolated_tag_o(), .late_delta_o(),
    .e2_txn_i(use_e2_txn_override ? e2_txn_override : e2_txn_bus),
    .query_txn_i(use_query_txn_override ? query_txn_override : end_query_txn),
    .chain_settled_o(chain_settled),
    .completion_valid_i(comp_vld_st), .completion_ctx_i(comp_ctx_st),
    .completion_gen_i(comp_gen_st), .completion_tag_i(comp_tag_st),
    .rvv_valid_i(rvv_vld_st), .rvv_ctx_i(rvv_ctx_st), .rvv_gen_i(rvv_gen_st),
    .rvv_op_seq_i(rvv_seq_st), .rvv_is_vtmv_i(rvv_vtmv_st),
    .reject_valid_i('0), .reject_ctx_i('0), .reject_gen_i('0), .reject_tag_i('0),
    .ctx_reset_i(entry_i),
    .settle_valid_o(), .settle_count_o(),
    .outstanding_o(st_outstanding), .stale_completion_o(), .overflow_o(), .fault_o(st_fault)
  );

  wire [C-1:0] engine_closed_eff;
  for (genvar c = 0; c < C; c++) begin : g_eng
    assign engine_closed_eff[c] = (st_outstanding[c] == '0) && engine_closed_i[c];
  end

  // Production cu_tile_issue (with cu_v4_end_gate instantiated inside)
  cu_tile_issue #(.C(C), .D(D), .INSTANCES(INST)) dut (
    .clk(clk), .rst_n(rst_n), .exec_i(exec_i), .valid_i(valid_i), .ctx_i(ctx_i),
    .inst_i(inst_i), .rs_i(rs_i), .frame_cpu_i(FRAME_CPU),
    .current_i(current_i), .entry_i(entry_i), .cancel_i(cancel_i),
    .engine_closed_i(engine_closed_eff), .end_drain_i(end_drain_i),
    .task_pairs_i(task_pairs_i),
    .chain_valid_i(chain_valid_i), .chain_i(chain_i),
    .wait_rel_valid_o(wait_rel_valid_o), .wait_rel_ok_o(wait_rel_ok_o),
    .phase_rel_o(phase_rel_o), .wait_rel_key_o(wait_rel_key_o),
    .chain_settled_i(chain_settled), .chain_operand_busy_i(chain_operand_busy_i),
    .stack_low_i(stack_low_i), .stack_top_i(stack_top_i),
    .s_vis_valid_i(s_vis_valid_i), .v_vis_valid_i(v_vis_valid_i),
    .s_vis_gen_i(s_vis_gen_i), .v_vis_gen_i(v_vis_gen_i),
    .s_vis_addr_i(s_vis_addr_i), .v_vis_addr_i(v_vis_addr_i), .v_vis_mask_i(v_vis_mask_i),
    .s_vis_bc_i(s_vis_bc_i), .end_query_txn_o(end_query_txn),
    .last_use_enable_i('0), .last_use_phase_i('0), .last_use_wait_mask_i('0),
    .lsu_outstanding_i('0), .v4_last_use_fire_o(), .v4_last_use_locked_o(),
    .v4_last_use_phase_gen_o(), .v4_last_use_pairs_o(),
    .phase_ordinal_i(phase_ordinal_i),
`ifdef CN_CU_MULTI
    .direct_drained_i('0),
    .select_i(select_i), .operation_valid_i(operation_valid_i), .operation_i(operation_i),
    .select_pc_i(select_pc_i), .issue_seq_i(issue_seq_i), .text_base_i(text_base_i),
    .redirect_i(redirect_i), .busy_i(busy_i),
    .accept_i(e2_valid & e2_is_tile), .accept_ctx_i(e2_ctx),
    .settle_i(settle_valid), .settle_ctx_i(settle_ctx), .settle_fire_i(settle_fire),
    .accept_step_i(e2_step), .settle_mt_i(settle_mt),
    .accept_tag_i(e2_tag), .settle_tag_i(settle_tag),
    .accept_pc_i(e2_pc), .settle_mtype_i(settle_mtype), .settle_vtype_i(settle_vtype),
    .settle_drain_i(settle_drain),
    .route_o(route_o), .pending_o(pending_o), .idle_o(idle_o),
    .selected_row_o(selected_row_o), .selected_group_o(selected_group_o),
    .selected_bank_o(selected_bank_o), .selected_txn_o(selected_txn_o),
    .selected_block_o(selected_block_o),
    .phase_id_o(phase_id_o), .mapping_o(mapping_o), .consumed_o(consumed_o),
    .input_allow_i(1'b1), .operands_closed_i(operands_closed_i),
    .input_offer_o(input_offer_o), .release_valid_o(release_valid_o), .release_txn_o(release_txn_o),
    .reject_o(reject_o), .select_fire_o(select_fire_o),
`else
    .direct_drained_i(n1_drained_banks), .n1_drain_started_i(n1_drain_started_banks),
    .n1_live_lease_o(n1_live_lease), .n1_open_o(n1_open), .n1_closing_o(n1_closing),
    .n1_ord_o(n1_ord), .n1_txn_o(n1_txn),
    .release_valid_o(release_valid_o), .release_txn_o(release_txn_o),
    .redirect_i(redirect_i), .phase_id_o(phase_id_o), .mapping_o(mapping_o),
    .consumed_o(consumed_o), .input_allow_i(1'b1), .operands_closed_i(operands_closed_i),
    .input_offer_o(input_offer_o),
`endif
    .open_o(open_o), .active_chains_o(active_chains_o), .parent_chain_o(parent_chain_o),
    .granted_phase_o(granted_phase_o), .parent_route_o(parent_route_o),
    .parent_txn_o(parent_txn_o), .incarnation_o(incarnation_o),
    .move_view_ok_i(1'b1), .move_offset_o(move_offset_o), .move_len_o(move_len_o),
    .owner_i(owner_i), .issue_gen_i(issue_gen_i), .program_epoch_i(program_epoch_i),
    .frame_gen_i(frame_gen_i), .frame_size_i(frame_size_i),
    .action_valid_i(action_valid_i), .a(act_i), .bind_cap_i(bind_cap_i),
    .chain_ordinal_i(chain_ordinal_i), .input_mask_i(input_mask_i), .output_mask_i(output_mask_i),
    .descs_i(descs_i), .desc_count_i(desc_count_i),
    .early_live_i(early_live_i), .early_known_i(early_known_i),
    .early_start_i(early_start_i), .early_len_i(early_len_i),
    .bridge_live_i(bridge_live_i), .bridge_write_i(bridge_write_i),
    .bridge_ctx_i(bridge_ctx_i), .bridge_addr_i(bridge_addr_i), .bridge_len_i(bridge_len_i),
    .legacy_fire_i(1'b0),
    .legacy_pass_o(legacy_pass_o), .ready_o(ready_o), .fault_o(fault_o), .rsp_o(rsp_o),
    .mfe_valid_o(mfe_valid_o), .mfe_ready_i(1'b1), .mfe_o(mfe_o),
    .term_valid_i(term_valid_i), .term_i(term_i), .term_ready_o(term_ready_o),
    .cancel_valid_o(cancel_valid_o), .cancel_txn_o(cancel_txn_o),
    .alloc_valid_o(alloc_valid_o), .alloc_can_i(alloc_can_w), .alloc_reject_i(alloc_reject_w),
    .alloc_key_o(alloc_key_o), .alloc_kind_o(alloc_kind_o),
    .comp_valid_o(comp_valid_o), .comp_ready_i(comp_stored_w), .comp_o(comp_o),
    .wait_valid_o(wait_valid_o), .wait_key_o(wait_key_o),
    .wait_ready_i(wait_ready_w), .wait_reject_i(wait_reject_w),
    .wait_park_i(wait_park_w), .wait_dok_i(wait_dok_w), .wait_dfail_i(wait_dfail_w),
    .armed_i(ev_armed_w), .wake_ok_i(ev_wake_ok_w), .wake_fail_i(ev_wake_fail_w),
    .outstanding_o(outstanding_o), .chain_active_o(chain_active_o),
    .mfe_inflight_o(mfe_inflight_o), .any_protocol_error_o(any_protocol_error_o)
  );

  integer checks;
  integer op_seq_ctr;

  task automatic tick;
    #2; clk = 1'b1; #2; clk = 1'b0; #1;
  endtask

  task automatic ck(input bit ok, input string msg);
    checks++;
    if (!ok) begin
      $fatal(1, "V4_14_ASSERT %s checks=%0d rdy=%0b flt=%0b st_out0=%0d st_flt=%0b mfe=%b",
             msg, checks, ready_o, fault_o, st_outstanding[0], st_fault, mfe_inflight_o);
    end
  endtask

  function automatic logic [31:0] mk_csrrwi(input logic [11:0] csr, input logic [4:0] uimm);
    return {csr, uimm, 3'b101, 5'd0, 7'h73};
  endfunction

  function automatic logic [63:0] mk_tag(input int c, input int seq_id);
    return (64'(owner_i[c].ctx.ctx_generation[15:0]) << 45) | (64'(seq_id) << 13) | 64'(c);
  endfunction

  task automatic clear_issue;
    valid_i = 1'b0; inst_i = 32'd0; rs_i = 32'd0; action_valid_i = 1'b0; act_i = '0;
    chain_valid_i = 1'b0; chain_i = '0; chain_ordinal_i = 6'd0;
    term_valid_i = 1'b0; term_i = '0;
    e2_valid = '0; e2_is_tile = '0; e2_ctx = '0; e2_gen = '0; e2_tag = '0; e2_pc = '0; e2_step = '0;
    settle_valid = '0; settle_ctx = '0; settle_fire = '0; settle_tag = '0;
    settle_mtype = '0; settle_vtype = '0; settle_drain = '0; settle_mt = '0; settle_step = '0;
    settle_vl = '0; settle_tn = '0; settle_prev_vl = '0;
    comp_vld_st = '0; comp_ctx_st = '0; comp_gen_st = '0; comp_tag_st = '0;
    rvv_vld_st = '0; rvv_vtmv_st = '0; rvv_ctx_st = '0; rvv_gen_st = '0; rvv_seq_st = '0;
    s_vis_valid_i = '0; v_vis_valid_i = '0;
`ifdef CN_CU_MULTI
    select_i = 1'b0; operation_valid_i = 1'b0; operation_i = '0;
`endif
  endtask

  task automatic setup_descs;
    launch_desc_t d_in, d_out;
    for (int i = 0; i < C * D; i++)
      descs_i[i*$bits(launch_desc_t) +: $bits(launch_desc_t)] = '0;
    d_in = '0;
    d_in.dir_in = 1'b1; d_in.readable = 1'b1; d_in.writable = 1'b0;
    d_in.binding_id = 64'd1; d_in.binding_generation = 64'd1;
    d_in.binding_offset = 64'd0; d_in.frame_offset = 64'd0;
    d_in.bytes = FRAME_SZ; d_in.binding_bytes = FRAME_SZ;
    d_out = '0;
    d_out.dir_in = 1'b0; d_out.readable = 1'b0; d_out.writable = 1'b1;
    d_out.binding_id = 64'd2; d_out.binding_generation = 64'd1;
    d_out.binding_offset = 64'd0; d_out.frame_offset = 64'd0;
    d_out.bytes = FRAME_SZ; d_out.binding_bytes = FRAME_SZ;
    for (int c = 0; c < C; c++) begin
      descs_i[(c*D + 0)*$bits(launch_desc_t) +: $bits(launch_desc_t)] = d_in;
      descs_i[(c*D + 1)*$bits(launch_desc_t) +: $bits(launch_desc_t)] = d_out;
      desc_count_i[c] = 6'd2;
    end
  endtask

`ifndef CN_CU_MULTI
  task automatic setup_n1_ops;
    for (int i = 0; i < 32; i++) n1_ops[i] = '0;
    for (int ch = 0; ch < 6; ch++) begin
      // seed [ch*0x20, ch*0x20+4), mac [+4,+8), drain [+8,+c)
      n1_ops[ch*3+0][0] = 64'(ch); n1_ops[ch*3+0][1] = 64'd1;
      n1_ops[ch*3+0][4] = 64'(ch*32); n1_ops[ch*3+0][5] = 64'(ch*32+4);
      n1_ops[ch*3+0][6] = 64'(FP); n1_ops[ch*3+0][7] = 64'(FVT);

      n1_ops[ch*3+1][0] = 64'(ch); n1_ops[ch*3+1][2] = 64'd1;
      n1_ops[ch*3+1][4] = 64'(ch*32+4); n1_ops[ch*3+1][5] = 64'(ch*32+8);
      n1_ops[ch*3+1][6] = 64'(BF2); n1_ops[ch*3+1][7] = 64'(BVT);

      n1_ops[ch*3+2][0] = 64'(ch); n1_ops[ch*3+2][3] = 64'd1;
      n1_ops[ch*3+2][4] = 64'(ch*32+8); n1_ops[ch*3+2][5] = 64'(ch*32+12);
      n1_ops[ch*3+2][6] = 64'(FP); n1_ops[ch*3+2][7] = 64'(FVT);
    end
    n1_op_count = 6'd18;
  endtask

  task automatic n1_cfg(input int c, input logic [3:0] op, input logic [31:0] mt_v, input logic [31:0] vt_v);
    clear_issue();
    settle_valid[0] = 1'b1; settle_ctx[0] = 1'(c); settle_step[0] = op;
    settle_mtype[0] = mt_v; settle_vtype[0] = vt_v;
    settle_tn[0] = (op == VME_OP_MSET_DIM);
    settle_fire[0] = 1'b1;
    tick();
    clear_issue();
  endtask
`endif

  task automatic do_phase_open(input int c, input int ev_id, input logic [31:0] deps, input int demand);
    clear_issue();
    ctx_i = 1'(c);
    issue_gen_i = owner_i[c].ctx.ctx_generation[15:0];
    valid_i = 1'b1;
    inst_i = mk_csrrwi(CU_CSR_ACTION_SUBMIT, 5'd0);
    action_valid_i = 1'b1;
    act_i[2] = 64'd1; // phase_req
    act_i[9] = 64'(demand);
    act_i[12] = 64'(ev_id);
    act_i[13] = {32'd0, deps};
    phase_ordinal_i = 6'd0;
    #1;
    ck(ready_o && !fault_o, "phase_open: must succeed");
    tick();
    clear_issue();
    // Wait for W6 publish of phase_open local terminal
    repeat (3) tick();
  endtask

  task automatic do_wait(input int c, input int ev_id, input bit exp_ok, input string tag_msg);
    clear_issue();
    ctx_i = 1'(c);
    issue_gen_i = owner_i[c].ctx.ctx_generation[15:0];
    valid_i = 1'b1;
    inst_i = mk_csrrwi(12'(CN_CSR_NEXUS_EVENT_WAIT), 5'(ev_id));
    #1;
    if (exp_ok) ck(ready_o && !fault_o, {tag_msg, " wait must succeed"});
    else        ck(fault_o, {tag_msg, " wait must fault"});
    tick();
    clear_issue();
  endtask

  task automatic do_chain_open(
    input int c, input int ch_ord, input int slot_id, input int bank_id,
    input int ev_id, input logic [31:0] deps, input bit exp_ok, input string tag_msg
  );
    clear_issue();
    ctx_i = 1'(c);
    issue_gen_i = owner_i[c].ctx.ctx_generation[15:0];
    valid_i = 1'b1;
    inst_i = mk_csrrwi(CU_CSR_ACTION_SUBMIT, 5'd1);
    action_valid_i = 1'b1;
    act_i[3] = 64'd1; // chain_req
    act_i[10] = 64'(slot_id);
    act_i[11] = 64'(bank_id);
    act_i[12] = 64'(ev_id);
    act_i[13] = {32'd0, deps};
    chain_valid_i = 1'b1;
    chain_ordinal_i = 6'(ch_ord);
    chain_i[0] = 64'd0; // phase_ordinal
    chain_i[1] = 64'd1; // stream=1 (phase_waited required)
    chain_i[2] = 64'd0;
    chain_i[3] = 64'd16;
    chain_i[4] = 64'd16;
    chain_i[5] = 64'd2;       // K=2 (1 TK2 MAC)
    chain_i[6] = 64'h0001;    // row_mask = {row 0}
    chain_i[7] = 64'hffff;
    chain_i[8] = 64'd2;       // slice_k=2
    chain_i[19] = 64'd0;      // first_group=0
    #1;
    if (exp_ok) ck(ready_o && !fault_o, {tag_msg, " chain_open must accept"});
    else        ck(fault_o, {tag_msg, " chain_open must fault"});
    tick();
    clear_issue();
  endtask

  task automatic do_move_submit(
    input int c, input bit inb, input int ev_id,
    input logic [31:0] frame_off, input logic [31:0] nbytes,
    output logic [31:0] out_txn
  );
    clear_issue();
    ctx_i = 1'(c);
    issue_gen_i = owner_i[c].ctx.ctx_generation[15:0];
    valid_i = 1'b1;
    inst_i = mk_csrrwi(CU_CSR_ACTION_SUBMIT, 5'd2);
    action_valid_i = 1'b1;
    act_i[0] = 64'(inb);
    act_i[1] = 64'(!inb);
    act_i[4] = 64'd0; // static
    act_i[5] = inb ? 64'd0 : 64'd1; // desc idx
    act_i[6] = {32'd0, frame_off};
    act_i[7] = {32'd0, frame_off};
    act_i[8] = {32'd0, nbytes};
    act_i[12] = 64'(ev_id);
    bind_cap_i[0] = 64'(inb);
    bind_cap_i[1] = 64'(!inb);
    bind_cap_i[2] = FRAME_SZ;
    #1;
    ck(ready_o && !fault_o && mfe_valid_o, "move_submit: must accept");
    out_txn = mfe_o.txn_id;
    tick();
    clear_issue();
  endtask

  task automatic do_move_complete(input logic [31:0] txn_id);
    clear_issue();
    term_valid_i = 1'b1;
    term_i = '0;
    term_i.txn_id = txn_id;
    term_i.final_state = MFE_COMPLETED;
    #1;
    ck(term_ready_o, "move_complete: term_ready must be 1");
    tick();
    clear_issue();
    repeat (2) tick();
  endtask

  // Execute a parent op (SEED, MAC, or DRAIN row 0) through real route/parent_check + u_settle.
  // If `settle_vme` is 1, also retire/commit the op in u_settle; else leave it outstanding and return tag/seq.
  task automatic run_parent_op(
    input int c, input int ch_ord, input logic [3:0] op_k, input bit settle_vme,
    output logic [63:0] out_tag, output logic [31:0] out_seq
  );
    automatic logic [31:0] rel_pc;
    automatic logic [31:0] mt_v, vt_v;
    automatic int seq_id;
    op_seq_ctr++;
    seq_id = op_seq_ctr;
    out_seq = 32'(seq_id);
    out_tag = mk_tag(c, seq_id);
    rel_pc = 32'(ch_ord * 32) + ((op_k == VME_OP_TILE_SEED) ? 32'd0 :
                                  (op_k == VME_OP_TILE_MAC)  ? 32'd4 : 32'd8);
    mt_v = (op_k == VME_OP_TILE_MAC) ? BF2 : FP;
    vt_v = (op_k == VME_OP_TILE_MAC) ? BVT : FVT;

`ifdef CN_CU_MULTI
    // Issue SELECT first (select_pc = parent_pc - 4, issue_seq = seq_id - 1)
    clear_issue();
    ctx_i = 1'(c);
    issue_gen_i = owner_i[c].ctx.ctx_generation[15:0];
    valid_i = 1'b1;
    select_i = 1'b1;
    operation_valid_i = 1'b1;
    operation_i[0] = 64'(ch_ord);
    operation_i[1] = 64'(op_k == VME_OP_TILE_SEED);
    operation_i[2] = 64'(op_k == VME_OP_TILE_MAC);
    operation_i[3] = 64'(op_k == VME_OP_TILE_DRAIN_MV);
    operation_i[4] = {32'd0, rel_pc};
    operation_i[5] = {32'd0, rel_pc + 32'd4};
    operation_i[6] = {32'd0, mt_v};
    operation_i[7] = {32'd0, vt_v};
    select_pc_i = 32'(TEXT_BASE) + rel_pc - 32'd4;
    issue_seq_i = 32'(seq_id - 1);
    #1;
    ck(select_fire_o && !fault_o, "multi_select: must fire");
    tick();
    clear_issue();
`else
    n1_cfg(c, VME_OP_MSET, mt_v, vt_v);
    n1_cfg(c, VME_OP_MSET_DIM, mt_v, vt_v);
`endif
    // E2 accept cycle
    e2_valid[0] = 1'b1; e2_is_tile[0] = 1'b1; e2_ctx[0] = 1'(c);
    e2_gen[0] = owner_i[c].ctx.ctx_generation[15:0];
    e2_tag[0] = out_tag;
    e2_pc[0] = 32'(TEXT_BASE) + rel_pc;
    e2_step[0] = op_k;
    #1;
    tick();
    // Settle cycle (E2+1)
    e2_valid = '0; e2_is_tile = '0;
    settle_valid[0] = 1'b1; settle_ctx[0] = 1'(c); settle_fire[0] = 1'b1;
    settle_tag[0] = out_tag; settle_mtype[0] = mt_v; settle_vtype[0] = vt_v;
    settle_drain[0] = 32'd0; settle_mt[0] = 4'd0; settle_step[0] = op_k;
    settle_vl[0] = 8'd16;
    #1;
`ifdef CN_CU_MULTI
    ck(reject_o[0] == 1'b0, "parent_op: multi settle must not reject");
`else
    ck(n1_reject[c][0] == 1'b0, "parent_op: n1 settle must not reject");
`endif
    tick();
    clear_issue();

    if (settle_vme) begin
      if (op_k == VME_OP_TILE_DRAIN_MV) begin
        rvv_vld_st[0] = 1'b1; rvv_vtmv_st[0] = 1'b1;
        rvv_ctx_st[0] = 1'(c); rvv_gen_st[0] = owner_i[c].ctx.ctx_generation[15:0];
        rvv_seq_st[0] = out_seq;
      end else begin
`ifdef CN_CU_MULTI
        // Commit on the lane that owns this chain's instance (instance 0 for slot 0)
        comp_vld_st[0] = 1'b1; comp_ctx_st[0] = 1'(c);
        comp_gen_st[0] = owner_i[c].ctx.ctx_generation[15:0];
        comp_tag_st[0] = out_tag;
`else
        comp_vld_st[0] = 1'b1; comp_ctx_st[0] = 1'(c);
        comp_gen_st[0] = owner_i[c].ctx.ctx_generation[15:0];
        comp_tag_st[0] = out_tag;
`endif
      end
      tick();
      clear_issue();
    end
  endtask

  task automatic retire_vme_op(input int c, input logic [3:0] op_k, input logic [63:0] tg, input logic [31:0] sq);
    clear_issue();
    if (op_k == VME_OP_TILE_DRAIN_MV) begin
      rvv_vld_st[0] = 1'b1; rvv_vtmv_st[0] = 1'b1;
      rvv_ctx_st[0] = 1'(c); rvv_gen_st[0] = owner_i[c].ctx.ctx_generation[15:0];
      rvv_seq_st[0] = sq;
    end else begin
      comp_vld_st[0] = 1'b1; comp_ctx_st[0] = 1'(c);
      comp_gen_st[0] = owner_i[c].ctx.ctx_generation[15:0];
      comp_tag_st[0] = tg;
    end
    tick();
    clear_issue();
  endtask

  task automatic pulse_s_vis(input int c, input logic [31:0] addr, input logic [2:0] bc);
    clear_issue();
    s_vis_valid_i[c] = 1'b1;
    s_vis_gen_i[c] = owner_i[c].ctx.ctx_generation[15:0];
    s_vis_addr_i[c] = addr;
    s_vis_bc_i[c] = bc;
    tick();
    clear_issue();
  endtask

  task automatic pulse_v_vis(input int c, input logic [31:0] addr, input logic [31:0] mask);
    clear_issue();
    v_vis_valid_i[c] = 1'b1;
    v_vis_gen_i[c] = owner_i[c].ctx.ctx_generation[15:0];
    v_vis_addr_i[c] = addr;
    v_vis_mask_i[c] = mask;
    tick();
    clear_issue();
  endtask

  task automatic check_end(input int c, input int ch_ord, input bit exp_ready, input string tag_msg);
    clear_issue();
    ctx_i = 1'(c);
    issue_gen_i = owner_i[c].ctx.ctx_generation[15:0];
    valid_i = 1'b1;
    inst_i = mk_csrrwi(CU_CSR_CHAIN_END, 5'(ch_ord));
    #1;
    ck(!fault_o, {tag_msg, " END must not fault"});
    ck(ready_o == exp_ready, {tag_msg, exp_ready ? " END must be ready" : " END must stall"});
    if (exp_ready) begin
      tick();
      clear_issue();
      repeat (3) tick(); // allow W6 local terminal publish
    end else begin
      clear_issue();
    end
  endtask

  logic [63:0] tg_tmp, tg_sib, tg_c0;
  logic [31:0] sq_tmp, sq_sib, sq_c0;
  logic [31:0] mv_disjoint, mv_peer, mv_ov, mv_dep, mv_y0, mv_cancel;

  initial begin
    checks = 0;
    op_seq_ctr = 10;
    rst_n = 1'b0;
    exec_i = 1'b1;
    current_i = 2'b11;
    entry_i = 2'b00;
    cancel_i = 2'b00;
    engine_closed_i = 2'b11;
    end_drain_i = 2'b11;
    operands_closed_i = 2'b11;
    redirect_i = 2'b00;
    chain_operand_busy_i = '0;
    stack_low_i[0] = 32'h7000; stack_top_i[0] = 32'h7c00;
    stack_low_i[1] = 32'h7000; stack_top_i[1] = 32'h7c00;
    early_live_i = '0; early_known_i = '1; early_start_i = '0; early_len_i = '0;
    bridge_live_i = '0; bridge_write_i = '0; bridge_ctx_i = '0; bridge_addr_i = '0; bridge_len_i = '0;
    input_mask_i = 32'd0; output_mask_i = 32'd0;
    use_e2_txn_override = 1'b0; e2_txn_override = '0;
    use_query_txn_override = 1'b0; query_txn_override = '0;
    for (int c = 0; c < C; c++) begin
      task_pairs_i[c] = (c == 0 || INST >= 2) ? PAIR_W'(1) : PAIR_W'(0);
      owner_i[c] = '0;
      owner_i[c].ctx.ctx_slot = 64'(c);
      owner_i[c].ctx.ctx_generation = 64'(c + 1);
      owner_i[c].task_key.task_id = 64'(c + 100);
      program_epoch_i[c] = 64'd1;
      frame_gen_i[c] = 64'(c + 1);
      frame_size_i[c] = FRAME_SZ;
    end
`ifdef CN_CU_MULTI
    text_base_i[0] = TEXT_BASE; text_base_i[1] = TEXT_BASE;
    busy_i = 4'b0000;
`else
    setup_n1_ops();
`endif
    setup_descs();
    clear_issue();
    tick(); rst_n = 1'b1;
    entry_i = 2'b11; tick(); entry_i = 2'b00; tick();

    // =========================================================================
    // Phase 0 on ctx0: open phase (ev=10) + wait(10), open C0 (ord=0, b0, ev=11)
    // & C1 (ord=1, b1, ev=12)
    // =========================================================================
    do_phase_open(0, 10, 32'd0, 1);
    do_wait(0, 10, 1'b1, "phase0_wait:");
    do_chain_open(0, 0, 0, 0, 11, 32'd0, 1'b1, "open_c0:");
    do_chain_open(0, 1, 0, 1, 12, 32'd0, 1'b1, "open_c1:");

    // Run C0 SEED + MAC (leave MAC unsettled first to test chain_engine!)
    run_parent_op(0, 0, VME_OP_TILE_SEED, 1'b1, tg_tmp, sq_tmp);
    run_parent_op(0, 0, VME_OP_TILE_MAC,  1'b0, tg_c0,  sq_c0);
    // Run C1 SEED + MAC (leave C1 MAC unsettled to test sibling non-interference!)
    run_parent_op(0, 1, VME_OP_TILE_SEED, 1'b1, tg_tmp, sq_tmp);
    run_parent_op(0, 1, VME_OP_TILE_MAC,  1'b0, tg_sib, sq_sib);
    // Drain C0 row 0 (settled in u_settle) while C0 MAC is STILL unsettled!
    run_parent_op(0, 0, VME_OP_TILE_DRAIN_MV, 1'b1, tg_tmp, sq_tmp);

    // -------------------------------------------------------------------------
    // 1. chain_engine: own C0 unsettled MAC MUST block C0 END; once C0 MAC
    //    settles, sibling C1 unsettled MAC + busy_i/operands MUST NOT block C0 END!
    // -------------------------------------------------------------------------
    check_end(0, 0, 1'b0, "chain_engine: own unsettled MAC blocks END");
    // Now settle C0 MAC, keep C1 MAC unsettled + engine_closed_i[0]=0 + C1 operand busy!
    retire_vme_op(0, VME_OP_TILE_MAC, tg_c0, sq_c0);
    engine_closed_i[0] = 1'b0; // sibling VME busy!
    chain_operand_busy_i[0][1] = 1'b1; // sibling C1 operand busy!
    // Also test own C0 operand busy blocks END:
    chain_operand_busy_i[0][0] = 1'b1;
    check_end(0, 0, 1'b0, "chain_operand: own operand busy blocks END");
    chain_operand_busy_i[0][0] = 1'b0;

    // -------------------------------------------------------------------------
    // 2. store_fence: related early store / bridge store MUST block C0 END;
    //    once store fence closes, C0 END succeeds even while C1 MAC & end_drain=0!
    // -------------------------------------------------------------------------
    end_drain_i[0] = 1'b0; // sibling C1 in ROB/RVV!
    early_live_i[1] = 1'b1; // ctx0 in-flight write!
    check_end(0, 0, 1'b0, "store_fence: early write blocks END");
    early_live_i[1] = 1'b0;
    bridge_live_i[1] = 1'b1; bridge_write_i[1] = 1'b1; bridge_ctx_i[1] = 32'd0;
    bridge_addr_i[1] = FRAME_CPU + 32'h2400; bridge_len_i[1] = 32'd32;
    check_end(0, 0, 1'b0, "store_fence: bridge write blocks END");
    bridge_live_i[1] = 1'b0; bridge_write_i[1] = 1'b0;
    // Pulse Y0 store visibility while C0.drain_started==1 & C1.drain_started==0 (CE-2A setup!)
    pulse_v_vis(0, FRAME_CPU + 32'h2400, 32'hffff_ffff);
    // Now C0 END MUST succeed despite sibling C1 MAC unsettled & end_drain_i[0]==0!
    check_end(0, 0, 1'b1, "store_fence: C0 END succeeds once own store/engine/operand closed");
    ck(!phase_rel_o[0], "chain_engine: phase_release must wait while sibling C1 running");

    // -------------------------------------------------------------------------
    // 3. reopen_guard (MAT-05 / MAT-20): bank 0 reopen refused before WAIT(11)!
    // -------------------------------------------------------------------------
    do_chain_open(0, 2, 0, 0, 13, 32'd0, 1'b0, "reopen_guard: bank0 reopen without WAIT must fail");
    do_wait(0, 11, 1'b1, "reopen_guard: wait C0");
    // Now bank 0 is closing & published & waited -> C2 (ord=2) reopen MUST succeed!
    do_chain_open(0, 2, 0, 0, 13, 32'd0, 1'b1, "reopen_guard: bank0 reopen after WAIT must pass");

    // -------------------------------------------------------------------------
    // 4. CE-2A + CE-2B + disjoint_mfe + peer_mfe
    // -------------------------------------------------------------------------
    // Submit outbound MOVE(Y0 = [0x2400, 0x2420)) delayed in flight (CE-2A)!
    do_move_submit(0, 1'b0, 1, 32'h2400, 32'd32, mv_y0);
    // Submit same-Context disjoint inbound prefetch MOVE(ev=4, [0x3000, 0x3040))!
    do_move_submit(0, 1'b1, 4, 32'h3000, 32'd64, mv_disjoint);

    // Finish C1 (ord=1, bank 1): settle C1 MAC, drain C1, write stack [0x7800, 0x7804) (CE-2B)
    // and disjoint Y1 [0x2800, 0x2820), then END C1 -> MUST NOT stall on mv_y0 or mv_disjoint!
    retire_vme_op(0, VME_OP_TILE_MAC, tg_sib, sq_sib);
    chain_operand_busy_i[0][1] = 1'b0;
    run_parent_op(0, 1, VME_OP_TILE_DRAIN_MV, 1'b1, tg_tmp, sq_tmp);
    pulse_s_vis(0, FRAME_CPU + 32'h7800, 3'd4); // CE-2B stack store (excluded!)
    pulse_v_vis(0, FRAME_CPU + 32'h2800, 32'hffff_ffff); // Y1 (disjoint from Y0=0x2400!)
    check_end(0, 1, 1'b1, "disjoint_mfe: C1 END succeeds with outbound Y0 + disjoint prefetch");
    do_wait(0, 12, 1'b1, "wait_c1:");

    // Complete mv_y0 and mv_disjoint, then submit peer ctx1 MOVE(ev=5) to isolate peer_mfe for C2:
    do_move_complete(mv_y0);
    do_move_complete(mv_disjoint);
    do_wait(0, 1, 1'b1, "wait_y0:");
    do_wait(0, 4, 1'b1, "wait_disjoint:");
    do_move_submit(1, 1'b1, 5, 32'h3000, 32'd64, mv_peer);

    // C2 (ord=2, bank 0): peer MFE (mv_peer on ctx1) STILL in flight -> C2 END MUST succeed!
    run_parent_op(0, 2, VME_OP_TILE_SEED,     1'b1, tg_tmp, sq_tmp);
    run_parent_op(0, 2, VME_OP_TILE_MAC,      1'b1, tg_tmp, sq_tmp);
    run_parent_op(0, 2, VME_OP_TILE_DRAIN_MV, 1'b1, tg_tmp, sq_tmp);
    // Open C3 (ord=3, bank 1) with unissued causal dep ev=7 (Watchpoint W2) BEFORE closing C2
    do_chain_open(0, 3, 0, 1, 14, (32'd1 << 7), 1'b1, "open_c3_w2:");
    check_end(0, 2, 1'b1, "peer_mfe: C2 END succeeds while peer ctx1 MFE in flight");
    do_wait(0, 13, 1'b1, "wait_c2:");
    do_move_complete(mv_peer);
    do_wait(1, 5, 1'b1, "wait_peer:");

    // -------------------------------------------------------------------------
    // 5. dep_mfe_w2: Watchpoint W2 unissued-to-flight causal dep MFE (ev=7)
    //    AND mfe_conflict: overlapping MFE (ev=6) blocks END!
    // -------------------------------------------------------------------------
    // Submit causal dep MOVE(ev=7) at disjoint [0x4000, 0x4040) AFTER C3 opened!
    do_move_submit(0, 1'b1, 7, 32'h4000, 32'd64, mv_dep);
    run_parent_op(0, 3, VME_OP_TILE_SEED,     1'b1, tg_tmp, sq_tmp);
    run_parent_op(0, 3, VME_OP_TILE_MAC,      1'b1, tg_tmp, sq_tmp);
    run_parent_op(0, 3, VME_OP_TILE_DRAIN_MV, 1'b1, tg_tmp, sq_tmp);
    // Simultaneous s_vis + v_vis fold (Watchpoint W1): [0x2000,0x2004) & [0x2100,0x2120)
    clear_issue();
    s_vis_valid_i[0] = 1'b1; s_vis_gen_i[0] = owner_i[0].ctx.ctx_generation[15:0];
    s_vis_addr_i[0] = FRAME_CPU + 32'h2000; s_vis_bc_i[0] = 3'd4;
    v_vis_valid_i[0] = 1'b1; v_vis_gen_i[0] = owner_i[0].ctx.ctx_generation[15:0];
    v_vis_addr_i[0] = FRAME_CPU + 32'h2100; v_vis_mask_i[0] = 32'hffff_ffff;
    tick(); clear_issue();
    // Causal dep ev=7 STILL in flight -> C3 END MUST stall!
    check_end(0, 3, 1'b0, "dep_mfe_w2: causal dep MFE blocks END");
    do_move_complete(mv_dep);
    do_wait(0, 7, 1'b1, "wait_dep:");
    // Now submit overlapping OUTBOUND MOVE(ev=6) touching [0x2000, 0x2020) (hits s_vis line!)
    do_move_submit(0, 1'b0, 6, 32'h2000, 32'd32, mv_ov);
    check_end(0, 3, 1'b0, "mfe_conflict: overlapping MFE blocks END");
    do_move_complete(mv_ov);
    do_wait(0, 6, 1'b1, "wait_ov:");
    // Open C4 (ord=4, bank 0) so we keep phase 0 active for cancel test below
    do_chain_open(0, 4, 0, 0, 15, 32'd0, 1'b1, "open_c4:");
    check_end(0, 3, 1'b1, "mfe_conflict: C3 END succeeds after overlapping MFE clears");
    do_wait(0, 14, 1'b1, "wait_c3:");

    // -------------------------------------------------------------------------
    // 6. vme_settle_tracker fail-closed check (query_txn==0 / ent_txn==0)
    // -------------------------------------------------------------------------
    // Inject an ent_txn==0 entry via override, confirm chain_settled==0 even for non-zero query!
    use_e2_txn_override = 1'b1; e2_txn_override = '0;
    use_query_txn_override = 1'b1; query_txn_override[0] = 32'hDEAD_BEEF;
    clear_issue();
    e2_valid[0] = 1'b1; e2_is_tile[0] = 1'b1; e2_ctx[0] = 1'b0;
    e2_gen[0] = owner_i[0].ctx.ctx_generation[15:0];
    e2_tag[0] = mk_tag(0, 999);
    e2_step[0] = VME_OP_TILE_DRAIN_MV;
    tick();
    e2_valid = '0; e2_is_tile = '0;
    #1;
    ck(chain_settled[0] == 1'b0, "settle_failclosed: registered ent_txn==0 must force chain_settled=0");
    query_txn_override[0] = 32'd0;
    #1;
    ck(chain_settled[0] == 1'b0, "settle_failclosed: query_txn==0 must fall back to outstanding==0");
    retire_vme_op(0, VME_OP_TILE_DRAIN_MV, mk_tag(0, 999), 32'd999);
    #1;
    ck(chain_settled[0] == 1'b1, "settle_failclosed: settles once cleared");
    use_e2_txn_override = 1'b0; use_query_txn_override = 1'b0;

    // -------------------------------------------------------------------------
    // 7. abort_narrow: Cancel with disjoint MFE in flight MUST NOT narrow
    //    abort_ready or deadlock vme_phase_group!
    // -------------------------------------------------------------------------
    do_move_submit(0, 1'b1, 8, 32'h5000, 32'd64, mv_cancel);
    engine_closed_i[0] = 1'b1;
    end_drain_i[0] = 1'b1;
    operands_closed_i[0] = 1'b1;
    cancel_i[0] = 1'b1;
    #1;
    // Disjoint MFE mv_cancel is STILL in flight -> abort_ready MUST be 0!
    ck(dut.v4_abort_ready[0] == 1'b0, "abort_narrow: cancel must wait for disjoint MFE");
    ck(dut.abort_chain[0] == '0, "abort_narrow: abort_chain must not fire while MFE inflight");
    tick();
    ck(dut.v4_abort_ready[0] == 1'b0, "abort_narrow: still held after cancel edge");
    // Complete mv_cancel (with MFE_CANCELLED) while end_drain_i[0]=0 -> STILL held!
    end_drain_i[0] = 1'b0;
    clear_issue();
    term_valid_i = 1'b1; term_i = '0; term_i.txn_id = mv_cancel; term_i.final_state = MFE_ISOLATED;
    tick(); clear_issue();
    #1;
    ck(dut.v4_abort_ready[0] == 1'b0, "abort_narrow: cancel must wait for global end_drain");
    // Now release global end_drain_i[0]=1 -> abort_ready goes 1, abort_chain fires, phase releases cleanly!
    end_drain_i[0] = 1'b1;
    begin
      automatic bit saw_release = 1'b0;
      for (int cyc = 0; cyc < 16; cyc++) begin
        #1;
        if (phase_rel_o[0]) saw_release = 1'b1;
        tick();
      end
      ck(saw_release, "abort_narrow: cancel must release phase without deadlocking vme_phase_group");
    end

    ck(!any_protocol_error_o && !st_fault, "final: zero protocol or settle faults");
`ifdef CN_CU_MULTI
    $display("V4_14_PASS tb_cu_v4_end_scope MULTI checks=%0d", checks);
`else
    $display("V4_14_PASS tb_cu_v4_end_scope V4_N1 checks=%0d", checks);
`endif
    $finish;
  end
endmodule
