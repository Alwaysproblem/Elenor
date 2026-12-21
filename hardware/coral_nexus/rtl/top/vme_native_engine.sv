// vme_native_engine.sv — C048 production VME integration block for oneTile.
//
// Instantiates the real C044 lease, C045 policy/declaration front, sealed
// asm-range classifier, per-op settle tracker, task flag window and the C033
// region event bridge. The scalar Tile top keeps its own program/install path;
// this block consumes the SAME install_service residency/identity authority and
// the Core's real settlement/accept/flag exports. It owns no data storage, no
// shadow RAM and no synthesized timing: every handshake is a module handshake.
`timescale 1ns/1ps
module vme_native_engine
  import c033_event_pkg::*;
  import vme_region_pkg::*;
  import vme_policy_pkg::*;
#(
  parameter int unsigned SLOTS           = 2,
  parameter int unsigned SETUP_SLOTS     = 8,
  parameter int unsigned CONTEXT_COUNT   = 2,
  parameter int unsigned N               = 4,
  parameter int unsigned RVV_LANES       = 4,
  parameter int unsigned VME_LANES       = 4,
  parameter int unsigned RV_RETIRE_LANES = 8,
  parameter int unsigned SLOT_BYTES      = 4096,
  parameter int unsigned MAX_RANGES      = 8,
  parameter int unsigned TAG_W           = 64,
  parameter int unsigned GEN_W           = 16,
  parameter int unsigned CTX_BITS        = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  parameter int unsigned SLOT_W          = (SLOTS <= 1) ? 1 : $clog2(SLOTS),
  parameter word_t      TILE_ID          = 64'd0,
  parameter word_t      PRODUCER_ID      = 64'd3
) (
`ifdef CN_CU_EXEC_N1
  input logic cu_exec_session_i,
  input logic [CONTEXT_COUNT-1:0] cu_live_i,cu_chain_i,
  output logic [CONTEXT_COUNT-1:0] cu_engine_closed_o,
  output logic [31:0] cu_instances_o32,
`ifdef CN_CU_R5_EXEC
  input logic [N-1:0] cu_r5_reject_i,
`endif
`ifdef CN_CU_MULTI
  input logic [CONTEXT_COUNT-1:0][3:0] cu_route_i,
  input logic [CONTEXT_COUNT-1:0] cu_isolated_i,
  input logic [N-1:0] cu_reject_i,
  input logic [2:0] cu_instances_i, input logic cu_fault_i,
  input logic [3:0] cu_commit_i, input logic [3:0][TAG_W-1:0] cu_commit_tag_i,
  input logic [15:0] cu_flag_valid_i, input logic [15:0][TAG_W-1:0] cu_flag_tag_i,
  input logic [15:0][4:0] cu_flag_bits_i,
  output logic [CONTEXT_COUNT-1:0][4:0] cu_late_delta_o,
  output logic [CONTEXT_COUNT-1:0][7:0] cu_matrix_count_o,
  output logic [CONTEXT_COUNT-1:0] cu_isolate_fire_o,
  output logic [CONTEXT_COUNT-1:0][63:0] cu_isolate_tag_o,
`else
`ifdef CN_CU_V4_EXEC
  input logic [CONTEXT_COUNT-1:0] cu_v4_n1_isolated_i,
  input logic cu_v4_n1_fault_i,
  output logic [CONTEXT_COUNT-1:0][4:0] cu_late_delta_o,
  output logic [CONTEXT_COUNT-1:0][7:0] cu_matrix_count_o,
  output logic [CONTEXT_COUNT-1:0] cu_isolate_fire_o,
  output logic [CONTEXT_COUNT-1:0][63:0] cu_isolate_tag_o,
`endif
`endif
`ifdef CN_CU_V4_EXEC
  input  logic [N-1:0][31:0]             cu_v4_e2_txn_i,
  input  logic [CONTEXT_COUNT-1:0][31:0] cu_v4_query_txn_i,
  output logic [CONTEXT_COUNT-1:0]       cu_v4_chain_settled_o,
`endif
`endif
  input  logic                              clk_i,
  input  logic                              rst_ni,

  // ---- trusted policy stream (C045; identity-bound) ----
  input  logic                              policy_load_valid_i,
  output logic                              policy_load_ready_o,
  input  logic [63:0]                       load_program_id_i,
  input  logic [63:0]                       load_version_i,
  input  logic [255:0]                      load_package_hash_i,
  input  logic [63:0]                       load_program_epoch_i,
  input  logic [63:0]                       load_slot_addr_i,
  input  logic [63:0]                       policy_load_word_i,

  // ---- sealed asm range stream (identity-bound, text-relative bytes) ----
  input  logic                              range_load_valid_i,
  output logic                              range_load_ready_o,
  input  logic [63:0]                       range_load_program_id_i,
  input  logic [63:0]                       range_load_version_i,
  input  logic [255:0]                      range_load_package_hash_i,
  input  logic [63:0]                       range_load_program_epoch_i,
  input  logic [63:0]                       range_load_slot_addr_i,
  input  logic [31:0]                       range_load_count_i,
  input  logic [63:0]                       range_begin_i,
  input  logic [63:0]                       range_end_i,
  input  logic                              range_first_i,
  input  logic                              range_last_i,

  // ---- C039/C040e residency + verified slot identity ----
  input  logic [SLOTS-1:0]                  is_resident_i,
  input  logic [SLOTS-1:0]                  is_ready_i,
  input  logic [SLOTS-1:0]                  is_slot_valid_i,
  input  logic [SLOTS-1:0]                  slot_ident_valid_i,
  input  logic [SLOTS*64-1:0]               slot_ident_pid_i,
  input  logic [SLOTS*64-1:0]               slot_ident_ver_i,
  input  logic [SLOTS*256-1:0]              slot_ident_hash_i,
  input  logic [SLOTS*64-1:0]               slot_ident_epoch_i,
  input  logic [SLOTS*64-1:0]               slot_ident_addr_i,
  input  logic [SLOTS*64-1:0]               slot_text_base_i,
  input  logic [SLOTS*64-1:0]               slot_text_len_i,

  // ---- per-Context launch identity (from launch_ctl) ----
  input  logic [CONTEXT_COUNT-1:0]          ctx_slot_valid_i,
  input  logic [CONTEXT_COUNT-1:0][SLOT_W-1:0] ctx_slot_i,
  input  logic [CONTEXT_COUNT-1:0][GEN_W-1:0]  ctx_gen_i,
  input  logic [CONTEXT_COUNT-1:0]          ctx_advance_gen_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    entry_program_id_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    entry_program_version_i,
  input  logic [CONTEXT_COUNT-1:0][31:0]    entry_program_epoch_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    entry_slot_addr_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    e1_mode_snapshot_i,

  output logic [SLOTS-1:0]                  policy_active_o,
  output logic [SLOTS-1:0]                  slot_is_vme_o,
  output logic [SLOTS-1:0]                  range_active_o,
  output logic                              policy_fault_o,
  // per-slot diagnostic LEVEL (see vme_policy_store): a live install without
  // an active or complete staged policy. NORMAL for scalar/RVV slots and NOT
  // part of fault_o — a VME slot in this state is held at launch_ctl's gate.
  output logic [SLOTS-1:0]                  slot_policy_missing_o,
  output logic                              range_fault_o,
  output logic [7:0]                        range_fault_code_o,

  // ---- Core E1 / E2 ----
  input  logic [CONTEXT_COUNT-1:0]          e1_req_valid_i,
  input  logic [CONTEXT_COUNT-1:0][31:0]    e1_head_op_seq_i,
  input  logic [CONTEXT_COUNT-1:0]          e1_redirect_i,
  output logic [CONTEXT_COUNT-1:0]          e1_allow_o,
  output logic [CONTEXT_COUNT-1:0]          e1_park_o,
  output logic [CONTEXT_COUNT-1:0]          e1_region_parked_o,

  input  logic [N-1:0]                      e2_accept_valid_i,
  input  logic [N-1:0][CTX_BITS-1:0]        e2_accept_ctx_i,
  input  logic [N-1:0]                      e2_accept_is_tile_i,
  input  logic [N-1:0][TAG_W-1:0]           e2_accept_tag_i,
  input  logic [N-1:0][TAG_W-1:0]           settle_tag_i,
  input  logic [N-1:0][3:0]                 e2_accept_op_class_i,

  // ---- Core settlement point (flat) & rejection ----
  input  logic [N-1:0]                      mc_inst_valid_i,
  input  logic [N-1:0][3:0]                 mc_op_class_i,
  input  logic [N-1:0][CTX_BITS-1:0]        mc_ctx_i,
  input  logic [N-1:0][3:0]                 mc_tile_idx_i,
  input  logic [N-1:0][1:0]                 mc_seed_kind_i,
  input  logic [N-1:0][2:0]                 mc_frm_i,
  input  logic [N-1:0]                      mc_clamp_viol_i,
  input  logic [N-1:0]                      mc_mset_is_tn_i,
  input  logic [N-1:0]                      mc_prev_vl_nz_i,
  input  logic [N-1:0]                      mc_settle_fire_i,
  input  logic [N-1:0][31:0]                mc_vtype_i,
  input  logic [N-1:0][31:0]                mc_mtype_i,
  input  logic [N-1:0][31:0]                mc_pc_i,
  input  logic [N-1:0][GEN_W-1:0]           mc_ctx_gen_i,
  output logic [N-1:0]                      mode_policy_reject_o,

  // ---- declaration carrier (legal CSRRWI rd=x0 to 0x7ca..0x7ce) ----
  input  logic [CONTEXT_COUNT-1:0]          decl_valid_i,
  input  logic [CONTEXT_COUNT-1:0][2:0]     decl_kind_i,
  input  logic [CONTEXT_COUNT-1:0][7:0]     decl_chain_i,
  output logic [CONTEXT_COUNT-1:0]          decl_ready_o,

  // ---- owner-qualified flag deltas ----
  input  logic [RVV_LANES-1:0]              rvv_fl_valid_i,
  input  logic [RVV_LANES-1:0][TAG_W-1:0]   rvv_fl_tag_i,
  input  logic [RVV_LANES-1:0][CTX_BITS-1:0] rvv_fl_ctx_i,
  input  logic [RVV_LANES-1:0][4:0]         rvv_fl_fflags_i,
  input  logic [RVV_LANES-1:0]              rvv_fl_vxsat_i,
  input  logic [VME_LANES-1:0]              vme_fl_valid_i,
  input  logic [VME_LANES-1:0][CTX_BITS-1:0] vme_fl_ctx_i,
  input  logic [VME_LANES-1:0][TAG_W-1:0]   vme_fl_tag_i,
  input  logic [VME_LANES-1:0][4:0]         vme_fl_fflags_i,
  // Real per-command VME retirement/commit (zvt.sv vmeRtVld + vmeRt.rob_tag).
  // Flags-valid is an exception ledger only and NEVER settles accepted ops.
  input  logic                              vme_commit_valid_i,
  input  logic [TAG_W-1:0]                  vme_commit_tag_i,
  // Architectural RVV retire for VTMV.V.T (excluded from vmeRt).
  input  logic [RV_RETIRE_LANES-1:0]        rvv_retire_valid_i,
  input  logic [RV_RETIRE_LANES-1:0][CTX_BITS-1:0] rvv_retire_ctx_i,
  input  logic [RV_RETIRE_LANES-1:0][GEN_W-1:0] rvv_retire_gen_i,
  input  logic [RV_RETIRE_LANES-1:0][31:0] rvv_retire_op_seq_i,
  input  logic [RV_RETIRE_LANES-1:0]        rvv_retire_is_vtmv_i,

  // ---- task window (real launch entry / C033 reliable completion) ----
  input  logic [CONTEXT_COUNT-1:0]          task_begin_valid_i,
  input  logic [CONTEXT_COUNT-1:0]          task_end_valid_i,
  input  logic [CONTEXT_COUNT-1:0]          task_end_ok_i,
  input  logic [CONTEXT_COUNT-1:0]          ctx_cancel_i,
  input  logic [CONTEXT_COUNT-1:0]          ctx_reset_i,
  input  logic [CONTEXT_COUNT-1:0]          ctx_task_exit_i,
  // Real state-free acknowledgements: END accepted + accepted ops settled +
  // the executing engines quiescent (not the launch path's w4_closed alone).
  input  logic [CONTEXT_COUNT-1:0]          engine_idle_i,
  input  logic [CONTEXT_COUNT-1:0]          vec_drain_i,
  input  logic                              mfe_quiescent_i,

  // ---- C033 allocation: launch client (c0) + shared event_table port ----
  input  logic                              launch_alloc_valid_i,
  output logic                              launch_alloc_ready_o,
  output logic                              launch_alloc_reject_o,
  input  event_key_t                        launch_alloc_key_i,
  input  logic [1:0]                        launch_alloc_kind_i,
  input  word_t                             launch_alloc_producer_i,
  input  word_t                             launch_alloc_future_i,
  output logic                              alloc_valid_o,
  input  logic                              alloc_ready_i,
  input  logic                              alloc_reject_i,
  output event_key_t                        alloc_key_o,
  output logic [1:0]                        alloc_kind_o,
  output word_t                             alloc_producer_o,
  output word_t                             alloc_future_o,
  output logic                              alloc_ack_side_o,
  output logic                              alloc_reject_side_o,

  // Internal region-event WAIT consumption (real WAIT, not comp_ready).
  output logic                              region_wait_valid_o,
  output context_key_t                      region_wait_ctx_o,
  output logic                              region_wait_all_o,
  output word_t                             region_wait_count_o,
  output event_key_t [3:0]                  region_wait_keys_o,
  input  logic                              region_wait_ready_i,
  input  logic                              region_wait_reject_i,
  output logic                              region_wait_fault_o,
  output logic                              region_comp_valid_o,
  input  logic                              region_comp_ready_i,
  output completion_t                       region_comp_o,

  // ---- per-Context flag evidence ----
  output logic [CONTEXT_COUNT-1:0]          snap_valid_o,
  output logic [CONTEXT_COUNT-1:0]          snap_ok_o,
  output logic [CONTEXT_COUNT-1:0]          snap_vme_valid_o,
  output logic [CONTEXT_COUNT-1:0][GEN_W-1:0] snap_ctx_gen_o,
  output logic [CONTEXT_COUNT-1:0][63:0]    snap_program_id_o,
  output logic [CONTEXT_COUNT-1:0][63:0]    snap_program_version_o,
  output logic [CONTEXT_COUNT-1:0][31:0]    snap_program_epoch_o,
  output logic [CONTEXT_COUNT-1:0][63:0]    snap_slot_addr_o,
  output logic [CONTEXT_COUNT-1:0][4:0]     snap_rvv_fflags_o,
  output logic [CONTEXT_COUNT-1:0]          snap_rvv_vxsat_o,
  output logic [CONTEXT_COUNT-1:0][4:0]     snap_vme_fflags_o,

  // ---- lease / fault observability ----
  output logic [CONTEXT_COUNT-1:0][2:0]     lease_phase_o,
  output logic [CONTEXT_COUNT-1:0]          lease_fault_valid_o,
  output logic [CONTEXT_COUNT-1:0][4:0]     lease_fault_code_o,
  output logic [CONTEXT_COUNT-1:0]          df_fault_pulse_o,
  output logic [CONTEXT_COUNT-1:0]          df_failed_o,
  output logic [CONTEXT_COUNT-1:0][5:0]     df_fault_code_o,
  output logic [CONTEXT_COUNT-1:0][3:0]     df_fault_group_o,
  output logic [CONTEXT_COUNT-1:0][31:0]    df_fault_op_seq_o,
  output logic [CONTEXT_COUNT-1:0]          region_busy_o,
  output logic [CONTEXT_COUNT-1:0]          region_ended_o,
  output logic [CONTEXT_COUNT-1:0]          obligations_closed_o,
  output logic                              fault_o,
  output logic [7:0]                        fault_code_o
);

  // Native ROB_TAG parent key layout (UopTag.scala NativeRobIdentity.pack):
  // [0]=ctx_slot, [4:1]=rob_slot, [12:5]=slot_generation,
  // [44:13]=owner_op_seq, [60:45]=ctx_generation. C1/C2 share the widths.
  function automatic logic [GEN_W-1:0] rob_tag_gen(input logic [TAG_W-1:0] tag);
    return tag[45 +: GEN_W];
  endfunction

`ifdef CN_CU_MULTI
  localparam int PHYSICAL_VME_INSTANCES=`CN_CU_INSTANCES;
  localparam int RETURN_LANES=PHYSICAL_VME_INSTANCES;
  localparam int FLAG_LANES=4*PHYSICAL_VME_INSTANCES;
  wire route_fault=cu_fault_i || cu_instances_i!=3'(PHYSICAL_VME_INSTANCES);
`else
  localparam int PHYSICAL_VME_INSTANCES=1,RETURN_LANES=VME_LANES,FLAG_LANES=VME_LANES;
`ifdef CN_CU_V4_EXEC
  wire route_fault=cu_exec_session_i && cu_v4_n1_fault_i;
`else
  wire route_fault=1'b0;
`endif
`endif
`ifdef CN_CU_EXEC_N1
  `include "cu_exec_carriers.svh"
  logic [CONTEXT_COUNT-1:0] legacy_e1_allow, legacy_e1_park;
  logic [N-1:0] exec_reject;
  // The W3 settlement bus uses 1 for VTZERO (0302 RvvFrontEnd); SEED_BIT_VTZERO=0
  // is the index in the authorization mask, not a value carried by the execution lane.
  localparam logic [1:0] SETTLE_SEED_VTZERO=2'd1;
`ifdef CN_CU_MULTI
  assign cu_instances_o32=32'(cu_instances_i);
`else
  assign cu_instances_o32=PHYSICAL_VME_INSTANCES;
`endif
  assign e1_allow_o=cu_exec_session_i ? (cu_live_i & cu_chain_i) : legacy_e1_allow;
  assign e1_park_o=cu_exec_session_i ? (e1_req_valid_i & ~e1_allow_o) : legacy_e1_park;
  always_comb begin
    for(int i=0;i<N;i++) begin
      int c,s;
      logic [3:0] cls;
      logic matrix_op,fp_mode,mac_mode,pc_ok,cancel_live_gen;
      c=int'(mc_ctx_i[i]); s=int'(ctx_slot_i[c]);cls=mc_op_class_i[i];
      matrix_op=cls inside {VME_OP_MSET,VME_OP_MSET_DIM,VME_OP_TILE_SEED,VME_OP_TILE_MAC,VME_OP_TILE_DRAIN_MV,VME_OP_TILE_STORE,VME_OP_TILE_DISCARD};
      fp_mode=mc_mtype_i[i]==CU_FP32_MTYPE && mc_vtype_i[i]==CU_FP32_VTYPE;
      mac_mode=mc_mtype_i[i]==CU_BF16_TK2_MTYPE && mc_vtype_i[i]==CU_BF16_TK2_VTYPE;
      pc_ok=ctx_slot_valid_i[c] && 64'(mc_pc_i[i])>=slot_text_base_i[s*64+:64] &&
            64'(mc_pc_i[i])-slot_text_base_i[s*64+:64]<slot_text_len_i[s*64+:64];
`ifdef CN_CU_V4_EXEC
      // V4-16: An instruction already in RvvFrontEnd belonging to the exact
      // live generation that was just cancelled drains as cancelled rather
      // than raising a spurious mode_policy_reject / FAULT_REPORT because
      // cu_live_i[c] dropped on cancel. Wrong-generation echoes still reject.
      cancel_live_gen=ctx_cancel_i[c] && (mc_ctx_gen_i[i]==ctx_gen_i[c]);
`else
      cancel_live_gen=1'b0;
`endif
      exec_reject[i]=mc_inst_valid_i[i] && !cancel_live_gen &&
        (!cu_live_i[c] || mc_ctx_gen_i[i]!=ctx_gen_i[c] || !pc_ok ||
        (matrix_op && (!cu_chain_i[c] || mc_clamp_viol_i[i] ||
`ifdef CN_CU_R5_EXEC
          // The same family/transition and actual settled parent check applies on N1
          // and multi. Multi must additionally consume its exact selected E2 receipt.
          cu_r5_reject_i[i] ||
`ifdef CN_CU_MULTI
          cu_reject_i[i] ||
`endif
          (cls==VME_OP_TILE_SEED && (mc_seed_kind_i[i]!=SETTLE_SEED_VTZERO || mc_frm_i[i]!=0)) ||
`else
`ifdef CN_CU_MULTI
          // Compare the settled mode and tile with this parent's accepted authorization.
          cu_reject_i[i] ||
`else
          !(fp_mode || mac_mode) ||
          ((cls inside {VME_OP_TILE_SEED,VME_OP_TILE_DRAIN_MV,VME_OP_TILE_MAC}) && mc_tile_idx_i[i]!=0) ||
          (cls==VME_OP_TILE_MAC && !mac_mode) ||
`endif
          (cls==VME_OP_TILE_SEED && (!fp_mode || mc_seed_kind_i[i]!=SETTLE_SEED_VTZERO || mc_frm_i[i]!=0)) ||
          (cls==VME_OP_TILE_DRAIN_MV && !fp_mode) ||
`endif
          cls inside {VME_OP_TILE_STORE,VME_OP_TILE_DISCARD})));
    end
  end
  logic [CONTEXT_COUNT-1:0] exec_mode_fault;
  always_comb begin
    exec_mode_fault='0;
    for(int i=0;i<N;i++) if(cu_exec_session_i && exec_reject[i]) exec_mode_fault[mc_ctx_i[i]]=1;
  end
  wire legacy_path=!cu_exec_session_i;
`else
  wire legacy_path=1'b1;
`endif
  vme_policy_pkg::slot_policy_t ctx_policy_w [CONTEXT_COUNT];

  // ---- policy store ----
  vme_policy_store #(
    .SLOTS(SLOTS), .SETUP_SLOTS(SETUP_SLOTS), .CONTEXT_COUNT(CONTEXT_COUNT),
    .SLOT_W(SLOT_W)
  ) u_policy (
    .clk_i(clk_i), .rst_ni(rst_ni),
    .policy_load_valid_i(policy_load_valid_i),
    .policy_load_ready_o(policy_load_ready_o),
    .load_program_id_i(load_program_id_i), .load_version_i(load_version_i),
    .load_package_hash_i(load_package_hash_i),
    .load_program_epoch_i(load_program_epoch_i),
    .load_slot_addr_i(load_slot_addr_i), .policy_load_word_i(policy_load_word_i),
    .is_resident_i(is_resident_i), .is_ready_i(is_ready_i),
    .is_slot_valid_i(is_slot_valid_i),
    .slot_ident_valid_i(slot_ident_valid_i),
    .slot_ident_pid_i(slot_ident_pid_i), .slot_ident_ver_i(slot_ident_ver_i),
    .slot_ident_hash_i(slot_ident_hash_i), .slot_ident_epoch_i(slot_ident_epoch_i),
    .slot_ident_addr_i(slot_ident_addr_i),
    .ctx_slot_valid_i(ctx_slot_valid_i), .ctx_slot_i(ctx_slot_i),
    .ctx_policy_o(ctx_policy_w),
    .slot_policy_active_o(policy_active_o), .slot_is_vme_o(slot_is_vme_o),
    .slot_drain_wl_o(), .slot_wait_ev_mask_o(),
    .policy_load_fault_o(policy_fault_o),
    .policy_missing_fault_o(slot_policy_missing_o),
    .pmu_policy_install_cnt_o(), .pmu_policy_invalidate_cnt_o()
  );
  // ---- C049 lane-class qualification of the sealed asm-range lookup ----
  // slot_is_vme_o is the authenticated class of each install slot: a policy
  // installed under the slot's verified identity and carrying is_vme. Only a
  // lane whose presenting Context resolved (ctx_slot_valid_i + ctx_slot_i,
  // both written by launch_ctl at the launch grant) to such a slot is subject
  // to the VME sealed-range lookup: its vset* classification, in_block claim
  // and the SLOT_NOT_RESIDENT verdict of a missing table. A lane of any other
  // authenticated class (scalar, RVV) is a plain vector configuration: no
  // range query, so a missing range table can never fault it. VME-only op
  // classes stay unconditional in vme_decl_front: an mset/mset_dim/tile op
  // without a live policy still fails closed (PFLT_SLOT_NOT_RESIDENT /
  // TOUCH_WITHOUT_BINDING), so a NULL policy is never read as a legal VME
  // lane — it merely is not a range-checked lane.
  logic [CONTEXT_COUNT-1:0] ctx_vme_class_w;
  logic [N-1:0] mc_range_query_w;
  always_comb begin
    automatic int qc;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      ctx_vme_class_w[c] = ctx_slot_valid_i[c] &&
        ((64'(ctx_slot_i[c]) < 64'(SLOTS)) && slot_is_vme_o[32'(ctx_slot_i[c])]);
    end
    for (int i = 0; i < N; i++) begin
      qc = (CONTEXT_COUNT == 1 || 64'(mc_ctx_i[i]) >= 64'(CONTEXT_COUNT))
           ? 0 : int'(mc_ctx_i[i]);
      mc_range_query_w[i] = mc_inst_valid_i[i] && ctx_vme_class_w[qc];
    end
  end


  // ---- sealed asm ranges + per-lane lookup ----
  logic [N-1:0] in_block, range_missing;
  vme_asm_range_table #(
    .SLOTS(SLOTS), .SETUP_SLOTS(SETUP_SLOTS), .CONTEXT_COUNT(CONTEXT_COUNT),
    .N(N), .MAX_RANGES(MAX_RANGES), .SLOT_BYTES(SLOT_BYTES),
    .GEN_W(64), .CTX_BITS(CTX_BITS), .SLOT_W(SLOT_W)
  ) u_range (
    .clk_i(clk_i), .rst_ni(rst_ni),
    .range_load_valid_i(range_load_valid_i), .range_load_ready_o(range_load_ready_o),
    .range_load_program_id_i(range_load_program_id_i),
    .range_load_version_i(range_load_version_i),
    .range_load_package_hash_i(range_load_package_hash_i),
    .range_load_program_epoch_i(range_load_program_epoch_i),
    .range_load_slot_addr_i(range_load_slot_addr_i),
    .range_begin_i(range_begin_i), .range_end_i(range_end_i),
    .range_first_i(range_first_i), .range_last_i(range_last_i),
    .range_load_count_i(range_load_count_i),
    .is_resident_i(is_resident_i), .is_ready_i(is_ready_i),
    .is_slot_valid_i(is_slot_valid_i),
    .slot_ident_valid_i(slot_ident_valid_i),
    .slot_ident_pid_i(slot_ident_pid_i), .slot_ident_ver_i(slot_ident_ver_i),
    .slot_ident_hash_i(slot_ident_hash_i), .slot_ident_epoch_i(slot_ident_epoch_i),
    .slot_ident_addr_i(slot_ident_addr_i),
    .slot_text_base_i(slot_text_base_i), .slot_text_len_i(slot_text_len_i),
    .query_valid_i(mc_range_query_w), .query_pc_i(mc_pc_i),
    .query_ctx_i(mc_ctx_i), .query_ctx_gen_i(q_ctx_gen64_w),
    .query_slot_valid_i(ctx_slot_valid_i), .query_slot_i(ctx_slot_i),
    .query_live_gen_i(ctx_gen64_w),
    .in_block_o(in_block), .range_missing_o(range_missing),
    .range_active_o(range_active_o), .range_count_o(),
    .load_fault_o(range_fault_o), .load_fault_code_o(range_fault_code_o),
    .busy_o()
  );

  // ---- software declaration carrier (already decoded by the Core) ----
  logic [CONTEXT_COUNT-1:0] decl_wr_valid, decl_end;
  logic [CONTEXT_COUNT-1:0][2:0] decl_wr_kind;
  logic [CONTEXT_COUNT-1:0][7:0] decl_wr_cid;
  always_comb begin
    // END is accepted ONLY by end_accept_i (lease STEP6). Presenting the
    // same END as a declaration write would re-arm a pending END in STEP7.
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      decl_end[c]     = decl_valid_i[c] && (decl_kind_i[c] == DECL_REGION_END);
      decl_wr_valid[c] = decl_valid_i[c] && (decl_kind_i[c] != DECL_REGION_END);
    end
    decl_wr_kind  = decl_kind_i;
    decl_wr_cid   = decl_chain_i;
  end
  assign decl_ready_o = {CONTEXT_COUNT{1'b1}};

  // ---- C044 lease ----
  logic [CONTEXT_COUNT-1:0] e2_valid_c;
  logic [CONTEXT_COUNT-1:0][2:0] e2_count_c;
  logic [CONTEXT_COUNT-1:0] settle_valid_c;
  logic [CONTEXT_COUNT-1:0][2:0] settle_count_c;
  logic [CONTEXT_COUNT-1:0] lease_obligations_closed_w;
  logic [CONTEXT_COUNT-1:0][6:0] lease_unsettled_w;
  logic [CONTEXT_COUNT-1:0] state_free_ack_w, state_free_seen_w;
  logic [CONTEXT_COUNT-1:0][63:0] lease_region_id_w;
  logic [CONTEXT_COUNT-1:0][63:0] ctx_gen64_w;
  logic [CONTEXT_COUNT-1:0][63:0] e1_head_seq64_w;
  logic [CONTEXT_COUNT-1:0] e2_parked_err_w;
  logic [CONTEXT_COUNT-1:0] e1_grant_w;
  logic [N-1:0] mode_reject_w;
  logic [N-1:0] reject_settle_w;
  logic [N-1:0][15:0] reject_settle_gen_w;
  logic [CONTEXT_COUNT-1:0] rdone_req_c;
  logic [CONTEXT_COUNT-1:0] w6_rdone_valid, w6_rdone_ack;
  logic [CONTEXT_COUNT-1:0][63:0] w6_rdone_id;
  logic [CONTEXT_COUNT-1:0][63:0] w6_rdone_gen;
  logic [CONTEXT_COUNT-1:0] w6_fail_valid, w6_fail_ack;
  logic [CONTEXT_COUNT-1:0][63:0] w6_fail_id;
  logic [CONTEXT_COUNT-1:0][63:0] w6_fail_gen;
  logic [CONTEXT_COUNT-1:0][4:0]  w6_fail_code;
  logic [CONTEXT_COUNT-1:0] df_fault_pulse, df_failed;
  logic [CONTEXT_COUNT-1:0][5:0] df_fault_code;
  logic [CONTEXT_COUNT-1:0][3:0] df_fault_group;
  logic [CONTEXT_COUNT-1:0][3:0] df_mode_state;
  logic [CONTEXT_COUNT-1:0][15:0] df_seeded;
  logic [CONTEXT_COUNT-1:0][POL_MAX_CHAINS-1:0][1:0] df_chain;
  logic [CONTEXT_COUNT-1:0] df_drain, df_pending, df_end;
  logic [CONTEXT_COUNT-1:0][2:0] df_pending_kind;
  logic [CONTEXT_COUNT-1:0][7:0] df_pending_cid, df_final_wl;
  logic [CONTEXT_COUNT-1:0] df_open_chain;
  logic [CONTEXT_COUNT-1:0][4:0] lease_fault_code_w;

  logic [N-1:0][63:0] q_ctx_gen64_w;
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      ctx_gen64_w[c]   = 64'(ctx_gen_i[c]);
      e1_head_seq64_w[c] = 64'(e1_head_op_seq_i[c]);
    end
    for (int i = 0; i < N; i++) q_ctx_gen64_w[i] = 64'(mc_ctx_gen_i[i]);
    for (int c = 0; c < CONTEXT_COUNT; c++)
      e2_parked_err_w[c] = 1'b0;
    for (int i = 0; i < N; i++) begin
      if (e2_accept_valid_i[i] && e2_accept_is_tile_i[i]) begin
        automatic int c;
        c = int'(e2_accept_ctx_i[i]);
        if ((c < CONTEXT_COUNT) && (lease_phase_o[c] == PHASE_PARKED))
          e2_parked_err_w[c] = 1'b1;
      end
    end
  end

  always_comb begin
    e2_valid_c = '0;
    e2_count_c = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      automatic logic [2:0] n;
      n = 3'd0;
      for (int i = 0; i < N; i++) begin
        if (e2_accept_valid_i[i] && e2_accept_is_tile_i[i] &&
            (32'(e2_accept_ctx_i[i]) == c) && (n != 3'd7)) n = n + 3'd1;
      end
      e2_count_c[c] = n;
      e2_valid_c[c] = (n != 3'd0);
    end
  end

  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      state_free_ack_w[c] = (lease_phase_o[c] == PHASE_END_DRAIN) && !state_free_seen_w[c] &&
                            (lease_unsettled_w[c] == 7'd0) &&
                            engine_idle_i[c] && vec_drain_i[c] &&
                            mfe_quiescent_i;
      // A request already latched in the lease must not be re-presented on
      // its ack cycle: the lease updates phase_d to REGION_DONE before its
      // same-cycle request check, which would otherwise see END_DRAIN=false
      // and raise FLT_REGION_DONE_BEFORE_END on a valid completion.
      rdone_req_c[c] = (lease_phase_o[c] == PHASE_END_DRAIN) &&
                       state_free_seen_w[c] && !settle_valid_c[c] &&
                       (lease_unsettled_w[c] == 7'd0) && !w6_rdone_valid[c];
    end
  end
  vme_region_lease #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .INSTANCES(PHYSICAL_VME_INSTANCES), .GEN_BITS(64),
    .OP_SEQ_BITS(64), .REGION_ID_BITS(64), .MODE_SNAP_BITS(64),
    .TICK_BITS(64), .CHAIN_ID_BITS(8)
  ) u_lease (
    .clk_i(clk_i), .rst_ni(rst_ni),
    .ctx_gen_i(ctx_gen64_w),
    .ctx_advance_gen_i(ctx_advance_gen_i),
    .ctx_redirect_i(e1_redirect_i), .ctx_cancel_i(ctx_cancel_i),
    .ctx_fault_i(df_fault_pulse),
    .decl_wr_valid_i(decl_wr_valid), .decl_wr_kind_i(decl_wr_kind),
    .decl_wr_chain_id_i(decl_wr_cid), .end_accept_i(decl_end),
    .e1_req_valid_i(e1_req_valid_i & {CONTEXT_COUNT{legacy_path}}), .e1_head_op_seq_i(e1_head_seq64_w),
    .e1_mode_snapshot_i(e1_mode_snapshot_i),
`ifdef CN_CU_EXEC_N1
    .e1_grant_o(e1_grant_w), .e1_park_o(legacy_e1_park), .e1_allow_o(legacy_e1_allow),
`else
    .e1_grant_o(e1_grant_w), .e1_park_o(e1_park_o), .e1_allow_o(e1_allow_o),
`endif
    .e1_grant_inst_o(), .e1_grant_region_id_o(),
    .e2_accept_valid_i(e2_valid_c & {CONTEXT_COUNT{legacy_path}}), .e2_accept_count_i(e2_count_c),
    .op_settle_valid_i(settle_valid_c & {CONTEXT_COUNT{legacy_path}}), .op_settle_count_i(settle_count_c),
    .state_free_i(state_free_ack_w), .region_done_req_i(rdone_req_c),
    .w6_region_done_valid_o(w6_rdone_valid),
    .w6_region_done_id_o(w6_rdone_id), .w6_region_done_gen_o(w6_rdone_gen),
    .w6_region_done_ack_i(w6_rdone_ack),
    .w6_fail_term_valid_o(w6_fail_valid), .w6_fail_term_id_o(w6_fail_id),
    .w6_fail_term_gen_o(w6_fail_gen), .w6_fail_term_code_o(w6_fail_code),
    .w6_fail_term_ack_i(w6_fail_ack),
    .region_busy_o(region_busy_o), .region_ended_o(region_ended_o),
    .wake_pulse_o(), .wake_inst_o(), .wake_region_id_o(),
    .obligations_closed_o(obligations_closed_o),
    .ctx_reusable_o(), .reuse_blocked_o(),
    .fault_valid_o(lease_fault_valid_o), .fault_code_o(lease_fault_code_w),
    .phase_o(lease_phase_o), .pending_valid_o(), .pending_kind_o(),
    .accepted_unsettled_o(lease_unsettled_w),
    .ctx_region_id_o(lease_region_id_w), .state_free_seen_o(state_free_seen_w), .drain_record_active_o(),
    .drain_record_gen_o(), .waiter_bitmap_o(), .waiter_count_o(),
    .waiter_req_tick_o(), .waiter_head_seq_o(), .waiter_mode_snap_o(),
    .waiter_gen_o(), .inst_busy_o(), .inst_owner_o(), .inst_owner_gen_o(),
    .inst_region_id_o(), .inst_last_grant_o(),
    .pmu_grant_cnt_o(), .pmu_park_cnt_o(), .pmu_wake_cnt_o(),
    .pmu_state_free_cnt_o(), .pmu_region_done_cnt_o(), .pmu_fail_term_cnt_o(),
    .pmu_fault_cnt_o(), .pmu_consume_cnt_o(), .pmu_redirect_clear_cnt_o(),
    .pmu_grant_settled_cnt_o()
  );
  assign lease_fault_code_o = lease_fault_code_w;
  assign e1_region_parked_o = e1_park_o;
  // obligations closed projection is used only to form a same-cycle request;
  // the lease still re-checks END/settle/state_free itself.
  assign lease_obligations_closed_w = obligations_closed_o;

  // ---- C045 declaration/mode front (flat -> typed adapter) ----
  vme_mode_policy_adapter #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .N(N), .CTX_BITS(CTX_BITS),
    .GEN_BITS(64)
  ) u_mode (
    .clk_i(clk_i), .rst_ni(rst_ni),
    .ctx_reset_i(ctx_reset_i),
    .ctx_gen_i(ctx_gen64_w),
    .ctx_redirect_i(e1_redirect_i), .ctx_cancel_i(ctx_cancel_i),
    .ctx_task_exit_i(ctx_task_exit_i),
    .ctx_inside_asm_block_i('0),
    .mode_check_inside_asm_block_i(in_block),
    .mode_check_inside_valid_i({N{1'b1}}),
    .mode_check_range_missing_i(range_missing),
    .ctx_policy_i(ctx_policy_w),
    .lease_phase_i(lease_phase_o), .e1_grant_i(e1_grant_w),
    .lease_fault_valid_i(lease_fault_valid_o),
    .lease_fault_code_i(lease_fault_code_w),
    .decl_wr_valid_i(decl_wr_valid), .decl_wr_kind_i(decl_wr_kind),
    .decl_wr_chain_id_i(decl_wr_cid), .end_accept_i(decl_end),
    .e2_accept_valid_i(e2_accept_valid_i & {N{legacy_path}}),
    .e2_accept_ctx_i(e2_accept_ctx_i),
    .e2_accept_op_class_i(e2_accept_op_class_i),
    .e2_accept_is_tile_i(e2_accept_is_tile_i),
    .e2_parked_accept_err_i(e2_parked_err_w),
    .mc_inst_valid_i(mc_inst_valid_i & {N{legacy_path}}), .mc_op_class_i(mc_op_class_i),
    .mc_ctx_i(mc_ctx_i), .mc_tile_idx_i(mc_tile_idx_i),
    .mc_seed_kind_i(mc_seed_kind_i), .mc_frm_i(mc_frm_i),
    .mc_clamp_viol_i(mc_clamp_viol_i), .mc_mset_is_tn_i(mc_mset_is_tn_i),
    .mc_prev_vl_nz_i(mc_prev_vl_nz_i), .mc_settle_fire_i(mc_settle_fire_i),
    .mc_vtype_i(mc_vtype_i), .mc_mtype_i(mc_mtype_i),
    .mode_policy_reject_o(mode_reject_w),
    .ctx_fault_pulse_o(df_fault_pulse), .ctx_failed_o(df_failed),
    .ctx_fault_code_o(df_fault_code), .ctx_fault_group_o(df_fault_group),
    .ctx_mode_state_o(df_mode_state), .ctx_tile_seeded_o(df_seeded),
    .ctx_chain_state_o(df_chain), .ctx_drain_active_o(df_drain),
    .ctx_pending_valid_o(df_pending), .ctx_pending_kind_o(df_pending_kind),
    .ctx_pending_chain_id_o(df_pending_cid),
    .ctx_end_accepted_o(df_end), .ctx_open_chain_any_o(df_open_chain),
    .ctx_final_drain_wl_o(df_final_wl),
    .pmu_mode_check_cnt_o(), .pmu_mode_trans_cnt_o(),
    .pmu_mode_restore_cnt_o(), .pmu_mode_reject_cnt_o(),
    .pmu_chain_first_cnt_o(), .pmu_chain_continue_cnt_o(),
    .pmu_chain_final_cnt_o(), .pmu_chain_single_ff_cnt_o(),
    .pmu_drain_op_cnt_o(), .pmu_fault_group_cnt_o(),
    .pmu_redirect_sticky_cnt_o()
  );

`ifdef CN_CU_EXEC_N1
  assign mode_policy_reject_o = cu_exec_session_i ? exec_reject : mode_reject_w;
`else
  assign mode_policy_reject_o = mode_reject_w;
`endif
  // A tile op that was E2-accepted but will never execute must return its own
  // E2 tag: policy-reject at this settlement beat, or frontend isolation
  // (walk_trap_seen / flush) where settle_fire is low. Never a ctx-wide clear.
  always_comb begin
    for (int i = 0; i < N; i++) begin
      reject_settle_w[i] = mc_inst_valid_i[i] &&
                           (mode_policy_reject_o[i] || !mc_settle_fire_i[i]);
      reject_settle_gen_w[i] = rob_tag_gen(settle_tag_i[i]);
    end
  end

  // ---- per-op settlement: E2 accepted tag <-> real completion tag ----
  logic [RETURN_LANES-1:0] comp_valid_w;
  logic [RETURN_LANES-1:0][CTX_BITS-1:0] comp_ctx_w;
  logic [RETURN_LANES-1:0][GEN_W-1:0] comp_gen_w;
  logic [RETURN_LANES-1:0][TAG_W-1:0] comp_tag_w;
  logic [FLAG_LANES-1:0][GEN_W-1:0] flag_gen_w;
  logic [FLAG_LANES-1:0][CTX_BITS-1:0] flag_ctx_w;
`ifdef CN_CU_MULTI
  logic [CONTEXT_COUNT-1:0][RETURN_LANES-1:0] captured_route;
  logic [N-1:0] drain;
  for(genvar c=0;c<CONTEXT_COUNT;c++) assign captured_route[c]=cu_route_i[c][RETURN_LANES-1:0];
  for(genvar i=0;i<N;i++) assign drain[i]=e2_accept_op_class_i[i]==VME_OP_TILE_DRAIN_MV;
`else
`ifdef CN_CU_V4_EXEC
  logic [N-1:0] drain;
  for(genvar i=0;i<N;i++) assign drain[i]=e2_accept_op_class_i[i]==VME_OP_TILE_DRAIN_MV;
`endif
`endif
  logic [N-1:0][GEN_W-1:0] e2_accept_gen_w;
  logic [RVV_LANES-1:0][GEN_W-1:0] rvv_gen_w;

  always_comb begin
    for (int i = 0; i < N; i++) e2_accept_gen_w[i] = rob_tag_gen(e2_accept_tag_i[i]);
    for (int i = 0; i < RVV_LANES; i++) rvv_gen_w[i] = rob_tag_gen(rvv_fl_tag_i[i]);
`ifdef CN_CU_MULTI
    for(int p=0;p<RETURN_LANES;p++) begin
      comp_valid_w[p]=cu_commit_i[p];
      comp_ctx_w[p]=cu_commit_tag_i[p][CTX_BITS-1:0];
      comp_gen_w[p]=rob_tag_gen(cu_commit_tag_i[p]);
      comp_tag_w[p]=cu_commit_tag_i[p];
    end
    for(int b=0;b<FLAG_LANES;b++) begin
      flag_gen_w[b]=rob_tag_gen(cu_flag_tag_i[b]);
      flag_ctx_w[b]=cu_flag_tag_i[b][CTX_BITS-1:0];
    end
`else
    comp_valid_w   = '0;
    comp_ctx_w     = '0;
    comp_gen_w     = '0;
    comp_tag_w     = '0;
    if (vme_commit_valid_i) begin
      comp_valid_w[0] = 1'b1;
      comp_ctx_w[0]   = vme_commit_tag_i[CTX_BITS-1:0];
      comp_gen_w[0]   = rob_tag_gen(vme_commit_tag_i);
      comp_tag_w[0]   = vme_commit_tag_i;
    end
    flag_ctx_w=vme_fl_ctx_i;
    for(int b=0;b<FLAG_LANES;b++) flag_gen_w[b]=rob_tag_gen(vme_fl_tag_i[b]);
`endif
  end

  logic [CONTEXT_COUNT-1:0] st_settle_valid;
  logic [CONTEXT_COUNT-1:0][2:0] st_settle_count;
  logic [CONTEXT_COUNT-1:0][$clog2(16+1)-1:0] st_outstanding;
`ifdef CN_CU_EXEC_N1
  for(genvar c=0;c<CONTEXT_COUNT;c++) assign cu_engine_closed_o[c]=st_outstanding[c]==0;
`ifdef CN_CU_MULTI
  // Same registered E2/VMERT/VTMV table as the closure gate, independent
  // of whether the issuing Context still has an active execution window.
  for(genvar c=0;c<CONTEXT_COUNT;c++) assign cu_matrix_count_o[c]=8'(st_outstanding[c]);
`else
`ifdef CN_CU_V4_EXEC
  for(genvar c=0;c<CONTEXT_COUNT;c++) assign cu_matrix_count_o[c]=8'(st_outstanding[c]);
`endif
`endif
`endif
  logic [CONTEXT_COUNT-1:0] st_stale, st_overflow;
  logic st_fault;
  logic flags_fault_w;

  vme_settle_tracker #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .ACCEPT_LANES(N),
    .COMPLETE_LANES(RETURN_LANES), .DEPTH(16), .TAG_W(TAG_W),
    .GEN_W(GEN_W), .CTX_BITS(CTX_BITS), .RV_RETIRE_LANES(RV_RETIRE_LANES)
  ) u_settle (
    .clk_i(clk_i), .rst_ni(rst_ni),
    .e2_accept_valid_i(e2_accept_valid_i),
    .e2_accept_is_tile_i(e2_accept_is_tile_i),
    .e2_accept_ctx_i(e2_accept_ctx_i),
    .e2_accept_gen_i(e2_accept_gen_w),
    .e2_accept_tag_i(e2_accept_tag_i),
`ifdef CN_CU_MULTI
    .route_i(captured_route),.drain_i(drain),
    .isolate_i(ctx_cancel_i & cu_isolated_i & {CONTEXT_COUNT{cu_exec_session_i}}),
    .isolate_gen_i(ctx_gen_i),.isolated_o(cu_isolate_fire_o),
    .isolated_tag_o(cu_isolate_tag_o),.late_delta_o(cu_late_delta_o),
`else
`ifdef CN_CU_V4_EXEC
    .drain_i(drain),
    .isolate_i(ctx_cancel_i & cu_v4_n1_isolated_i & {CONTEXT_COUNT{cu_exec_session_i}}),
    .isolate_gen_i(ctx_gen_i),.isolated_o(cu_isolate_fire_o),
    .isolated_tag_o(cu_isolate_tag_o),.late_delta_o(cu_late_delta_o),
`endif
`endif
`ifdef CN_CU_V4_EXEC
    .e2_txn_i(cu_v4_e2_txn_i),
    .query_txn_i(cu_v4_query_txn_i),
    .chain_settled_o(cu_v4_chain_settled_o),
`endif
    .completion_valid_i(comp_valid_w), .completion_ctx_i(comp_ctx_w),
    .completion_gen_i(comp_gen_w), .completion_tag_i(comp_tag_w),
    .rvv_valid_i(rvv_retire_valid_i), .rvv_ctx_i(rvv_retire_ctx_i),
    .rvv_gen_i(rvv_retire_gen_i), .rvv_op_seq_i(rvv_retire_op_seq_i),
    .rvv_is_vtmv_i(rvv_retire_is_vtmv_i),
    .reject_valid_i(reject_settle_w), .reject_ctx_i(mc_ctx_i),
    .reject_gen_i(reject_settle_gen_w), .reject_tag_i(settle_tag_i),
    .ctx_reset_i(ctx_reset_i),
    .settle_valid_o(st_settle_valid), .settle_count_o(st_settle_count),
    .outstanding_o(st_outstanding), .stale_completion_o(st_stale),
    .overflow_o(st_overflow), .fault_o(st_fault)
  );
  assign settle_valid_c = st_settle_valid;
  assign settle_count_c = st_settle_count;

  // ---- task-window flag evidence ----
  vme_flags_window #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .RVV_LANES(RVV_LANES),
    .VME_LANES(FLAG_LANES), .GEN_W(GEN_W), .CTX_BITS(CTX_BITS)
  ) u_flags (
    .clk_i(clk_i), .rst_ni(rst_ni),
    .rvv_delta_valid_i(rvv_fl_valid_i), .rvv_delta_ctx_i(rvv_fl_ctx_i),
    .rvv_delta_gen_i(rvv_gen_w), .rvv_delta_fflags_i(rvv_fl_fflags_i),
    .rvv_delta_vxsat_i(rvv_fl_vxsat_i),
    .vme_delta_ctx_i(flag_ctx_w),.vme_delta_gen_i(flag_gen_w),
`ifdef CN_CU_MULTI
    .vme_delta_valid_i(cu_flag_valid_i[FLAG_LANES-1:0]),.vme_delta_fflags_i(cu_flag_bits_i[FLAG_LANES-1:0]),
`else
    .vme_delta_valid_i(vme_fl_valid_i), .vme_delta_fflags_i(vme_fl_fflags_i),
`endif
    .task_begin_valid_i(task_begin_valid_i),
    .task_begin_ctx_gen_i(ctx_gen_i),
    .task_begin_program_id_i(entry_program_id_i),
    .task_begin_program_version_i(entry_program_version_i),
    .task_begin_program_epoch_i(entry_program_epoch_i),
    .task_begin_slot_addr_i(entry_slot_addr_i),
    .task_end_valid_i(task_end_valid_i), .task_end_ok_i(task_end_ok_i),
    .ctx_cancel_i(ctx_cancel_i), .ctx_reset_i(ctx_reset_i),
    .snap_valid_o(snap_valid_o), .snap_ok_o(snap_ok_o),
    .snap_vme_valid_o(snap_vme_valid_o), .snap_ctx_gen_o(snap_ctx_gen_o),
    .snap_program_id_o(snap_program_id_o),
    .snap_program_version_o(snap_program_version_o),
    .snap_program_epoch_o(snap_program_epoch_o),
    .snap_slot_addr_o(snap_slot_addr_o),
    .snap_rvv_fflags_o(snap_rvv_fflags_o),
    .snap_rvv_vxsat_o(snap_rvv_vxsat_o),
    .snap_vme_fflags_o(snap_vme_fflags_o),
    .window_open_o(), .fault_o(flags_fault_w)
  );

  // ---- reliable region_done / fail terminal events ----
  logic reg_alloc_valid, reg_alloc_ready, reg_alloc_reject;
  event_key_t reg_alloc_key;
  logic [1:0] reg_alloc_kind;
  word_t reg_alloc_producer, reg_alloc_future;

  vme_region_event_bridge #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .GEN_W(64),
    .TILE_ID(TILE_ID), .PRODUCER_ID(PRODUCER_ID)
  ) u_reg_event (
    .clk_i(clk_i), .rst_ni(rst_ni),
    .lease_phase_i(lease_phase_o),
    .ctx_region_id_i(lease_region_id_w),
    .ctx_gen_i(ctx_gen64_w),
    .ctx_reset_i(ctx_reset_i),
    .region_done_valid_i(w6_rdone_valid), .region_done_id_i(w6_rdone_id),
    .region_done_gen_i(w6_rdone_gen), .region_done_ack_o(w6_rdone_ack),
    .fail_term_valid_i(w6_fail_valid), .fail_term_id_i(w6_fail_id),
    .fail_term_gen_i(w6_fail_gen), .fail_term_code_i(w6_fail_code),
    .fail_term_ack_o(w6_fail_ack),
    .alloc_valid_o(reg_alloc_valid), .alloc_ready_i(reg_alloc_ready),
    .alloc_reject_i(reg_alloc_reject),
    .alloc_key_o(reg_alloc_key), .alloc_kind_o(reg_alloc_kind),
    .alloc_producer_o(reg_alloc_producer), .alloc_future_o(reg_alloc_future),
    .comp_valid_o(region_comp_valid_o), .comp_ready_i(region_comp_ready_i),
    .comp_o(region_comp_o),
    .fault_o(), .fault_ctx_o(),
    .wait_valid_o(region_wait_valid_o), .wait_ctx_o(region_wait_ctx_o),
    .wait_all_o(region_wait_all_o), .wait_count_o(region_wait_count_o),
    .wait_keys_o(region_wait_keys_o),
    .wait_ready_i(region_wait_ready_i), .wait_reject_i(region_wait_reject_i),
    .wait_fault_o(region_wait_fault_o)
  );

  // ---- C033 allocation arbitration ----
  c033_alloc_arbiter #(.TILE_ID(TILE_ID)) u_alloc (
    .clk_i(clk_i), .rst_ni(rst_ni),
    .c0_valid_i(launch_alloc_valid_i), .c0_ready_o(launch_alloc_ready_o),
    .c0_key_i(launch_alloc_key_i), .c0_kind_i(launch_alloc_kind_i),
    .c0_producer_i(launch_alloc_producer_i), .c0_future_i(launch_alloc_future_i),
    .c0_reject_o(launch_alloc_reject_o), .c0_ack_o(),
    .c1_valid_i(reg_alloc_valid), .c1_ready_o(reg_alloc_ready),
    .c1_key_i(reg_alloc_key), .c1_kind_i(reg_alloc_kind),
    .c1_producer_i(reg_alloc_producer), .c1_future_i(reg_alloc_future),
    .c1_reject_o(reg_alloc_reject), .c1_ack_o(),
    .alloc_valid_o(alloc_valid_o), .alloc_ready_i(alloc_ready_i),
    .alloc_reject_i(alloc_reject_i), .alloc_key_o(alloc_key_o),
    .alloc_kind_o(alloc_kind_o), .alloc_producer_o(alloc_producer_o),
    .alloc_future_o(alloc_future_o),
    .ack_side_o(alloc_ack_side_o), .reject_side_o(alloc_reject_side_o)
  );

  // Align df_fault_pulse_o and rejecting op_seq to the registered cycle where
  // vme_decl_front's fault_code_q and fault_group_q are valid (T+1 after the
  // combinational df_fault_pulse / mode_reject_w beat).
  logic [CONTEXT_COUNT-1:0]        df_fault_pulse_q;
  logic [CONTEXT_COUNT-1:0][31:0]  df_fault_op_seq_q;
  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      df_fault_pulse_q  <= '0;
      df_fault_op_seq_q <= '0;
    end else begin
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (ctx_reset_i[c]) begin
          df_fault_pulse_q[c]  <= 1'b0;
          df_fault_op_seq_q[c] <= 32'd0;
        end else begin
`ifdef CN_CU_EXEC_N1
          df_fault_pulse_q[c] <= df_fault_pulse[c] || exec_mode_fault[c];
          if (df_fault_pulse[c] || exec_mode_fault[c]) begin
`else
          df_fault_pulse_q[c] <= df_fault_pulse[c];
          if (df_fault_pulse[c]) begin
`endif
            automatic logic found_seq;
            automatic logic [31:0] rej_seq;
            found_seq = 1'b0;
            rej_seq   = 32'd0;
            for (int i = 0; i < N; i++) begin
              if (!found_seq && mc_inst_valid_i[i] && mode_policy_reject_o[i] &&
                  (32'(mc_ctx_i[i]) == c)) begin
                found_seq = 1'b1;
                rej_seq   = settle_tag_i[i][44:13];
              end
            end
            df_fault_op_seq_q[c] <= rej_seq;
          end
        end
      end
    end
  end
  assign df_fault_pulse_o  = df_fault_pulse_q;
`ifdef CN_CU_EXEC_N1
  assign df_failed_o = cu_exec_session_i ? (exec_mode_fault | df_fault_pulse_q) : (df_failed | df_fault_pulse);
  for(genvar c=0;c<CONTEXT_COUNT;c++) begin
    assign df_fault_code_o[c] = cu_exec_session_i ? PFLT_MODE_NOT_IN_TABLE : df_fault_code[c];
    assign df_fault_group_o[c] = cu_exec_session_i ? pflt_group(PFLT_MODE_NOT_IN_TABLE) : df_fault_group[c];
  end
`else
  assign df_failed_o       = df_failed | df_fault_pulse;
  assign df_fault_code_o   = df_fault_code;
  assign df_fault_group_o  = df_fault_group;
`endif
  assign df_fault_op_seq_o = df_fault_op_seq_q;

  // slot_policy_missing_o is deliberately NOT in this reduction: it is a
  // per-slot diagnostic that is the NORMAL state of scalar/RVV installs.
  assign fault_o = route_fault | st_fault | policy_fault_o | range_fault_o | flags_fault_w | region_wait_fault_o;
  // Use sealed C017 CN_FAULT_CODE_ENGINE_INTERNAL_FAULT (6) for non-range
  // internal invariant faults rather than UNSUPPORTED_ABI (1).
  assign fault_code_o = range_fault_o ? range_fault_code_o : 8'd6;

endmodule
