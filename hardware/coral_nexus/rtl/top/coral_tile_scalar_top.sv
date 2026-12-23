// coral_tile_scalar_top.sv — C040e complete oneTile scalar top (final integration).
//
// The real Tile: the emitted external-LSU Nexus Core (through nexus_core_wrap),
// the C038 scalar-helper issue adapter, the C031 lsu_mslot owning the only
// shared l1_bank, the C040d mfe_top -> mfe_l1_port local leg into the SAME
// bank, the C033 event_table, the C040a control endpoint (sole terminal_store/
// reset_endpoint/Arena/Frame owner), the C039 install_service with the real
// C030 l1_program_port, the C034 first_fault_latch, and the wire bridges
// (program_bridge, mem_bridge, ctrl_fwd_consumer) of this directory.
//
// Channel order of the C ABI flat ports: 0=CTRL, 1=EVENT, 2=PROGRAM,
// 3=MEMORY, 4=DEBUG. DEBUG is not implemented by this Tile: g2t DEBUG frames
// are consumed and counted (unsupported), and no T2G DEBUG frame is ever
// produced.
`timescale 1ns/1ps
`ifdef CN_CU_R5_EXEC
`include "cu_r5_slice.svh"
`endif
`ifdef CN_CU_V4_EXEC
`include "cu_v4_slice.svh"
`endif
module coral_tile_scalar_top
  import c033_event_pkg::*;
  import c034_reset_pkg::*;
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
  import c032_mfe_pkg::*;
  import c040_endpoint_pkg::*;
  import c038_scalar_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = C2_CONTEXTS,
  parameter word_t TILE_ID = 64'd0,
  parameter int unsigned TICKET_ENTRIES = 16,
  parameter int unsigned SRAM_BYTES = 8192,
  parameter int unsigned PROG_SLOTS = 2,
  parameter int unsigned SLOT_BYTES = 4096,
  parameter int unsigned RETIRE_LANES = 8,
  localparam int unsigned BANKS = BANK_COUNT,
  localparam int unsigned NSLOTS = SLOT_COUNT,
  localparam int unsigned PROG_SLOT_W = (PROG_SLOTS <= 1) ? 1 : $clog2(PROG_SLOTS),
  localparam int unsigned CTX_AW = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  localparam int unsigned BANK_IDX_W = (BANKS <= 1) ? 1 : $clog2(BANKS),
  localparam int unsigned BANK_ADDR_W = (BANK_BYTES <= 1) ? 1 : $clog2(BANK_BYTES),
  localparam int unsigned BANK_LEN_W = $clog2(BANK_BYTES + 1),
  localparam int unsigned BYTE_AW = $clog2(BANK_BYTES) + 1,
  localparam int unsigned EP_DESC_W = $bits(launch_desc_t),
  // endpoint launch-table slots per context: the endpoint is instantiated
  // with its default DESC_SLOTS = SLOT_COUNT, and launch_ctl consumes the
  // same shape, so the value is fixed here once rather than restated.
`ifdef CN_CU_EXEC_N1
  localparam int unsigned EP_DESC_SLOTS = 32,
`else
  localparam int unsigned EP_DESC_SLOTS = SLOT_COUNT,
`endif
  localparam int unsigned BIND_ID_W = 7
) (
  input  logic clk,
  input  logic rst_n,

  // ---- uniform C ABI link: channels 0..4 = CTRL/EVENT/PROGRAM/MEMORY/DEBUG ----
  input  logic [4:0]     g2t_valid,
  output logic [4:0]     g2t_ready,
  input  logic [24:0]    g2t_words_flat,
  input  logic [5439:0]  g2t_frame_flat,
  output logic [4:0]     t2g_valid,
  input  logic [4:0]     t2g_ready,
  output logic [24:0]    t2g_words_flat,
  output logic [5439:0]  t2g_frame_flat,

  output logic [31:0]    fatal_code,
  output logic [63:0]    posedge_count,
  output logic [63:0]    dbg_last_g2t_word0_64,

  // ---- trusted setup (verified package/ELF metadata; ABI v2) ----
  input  logic         setup_valid_i,
  output logic         setup_ready_o,
  input  logic [63:0]  setup_program_id_i64,
  input  logic [63:0]  setup_version_i64,
  input  logic [255:0] setup_package_hash_i256,
  input  logic [63:0]  setup_program_epoch_i64,
  input  logic [63:0]  setup_slot_i64,
  input  logic [63:0]  setup_text_base_i64,
  input  logic [63:0]  setup_text_len_i64,
  input  logic [255:0] setup_text_digest_i256,
  input  logic [63:0]  setup_entry_pc_i64,
`ifdef CN_CU_EXEC_N1
  input logic cu_exec_session_i,cu_table_valid_i,cu_table_slot_i,
  // Testbench stimulus is independent of passive P1 capture. Zero is transparent.
  input logic [2:0] cu_bad_param_i,
  input logic cu_bad_generation_i,cu_bad_direction_i,
  input logic [4:0] cu_test_action_i,
  input logic [31:0] cu_test_value_i,cu_read_hold_i,cu_write_hold_i,
`ifdef CN_CU_MULTI
  input logic [31:0] cu_consume_hold_i,
`else
`ifdef CN_CU_V4_EXEC
  input logic [31:0] cu_consume_hold_i,
`endif
`endif
`ifdef CN_CU_V4_EXEC
  input logic [31:0] cu_v4_sread_hold_i,cu_v4_swrite_hold_i,cu_v4_vread_hold_i,
  input  logic        cu_v4_lu_ready_i,
  output logic        cu_v4_lu_valid_o,
  output logic [63:0] cu_v4_lu_schema_ver_o,
  output logic [63:0] cu_v4_lu_launch_gen_o,
  output logic [63:0] cu_v4_lu_root_launch_gen_o,
  output logic [63:0] cu_v4_lu_dispatch_ord_o,
  output logic [63:0] cu_v4_lu_task_id_o,
  output logic [63:0] cu_v4_lu_ctx_handle_o,
  output logic [63:0] cu_v4_lu_tile_id_o,
  output logic [63:0] cu_v4_lu_ctx_slot_o,
  output logic [63:0] cu_v4_lu_ctx_gen_o,
  output logic [63:0] cu_v4_lu_prog_epoch_o,
  output logic [63:0] cu_v4_lu_frame_gen_o,
  output logic [63:0] cu_v4_lu_phase_gen_o,
  output logic [63:0] cu_v4_lu_ticket_key_o,
  output logic [63:0] cu_v4_lu_release_seq_o,
  output logic [63:0] cu_v4_lu_granted_pairs_o,
  output logic [63:0] cu_v4_lu_released_pairs_o,
  output logic [63:0] cu_v4_lu_released_terms_o,
  // V4-16: read-only invalidated-slot epoch mask and late-echo drop/reject counters.
  output logic [PROG_SLOTS-1:0] cu_v4_inv_epoch_mask_o,
  output logic [63:0] cu_v4_stale_cancels_o,
  output logic [63:0] cu_v4_stale_retires_o,
  output logic [63:0] cu_v4_stale_mem_rsps_o,
  output logic [63:0] cu_v4_reset_req_rejects_o,
  output logic [63:0] cu_v4_wire_ev_refused_o,
  output logic [63:0] cu_v4_cancel_faults_o,
`endif
`ifdef CN_CU_R5_EXEC
  input logic [10:0] cu_table_index_i,cu_table_count_i,
`else
  input logic [9:0] cu_table_index_i,cu_table_count_i,
`endif
  input logic [63:0] cu_table_word_i64,
  output logic cu_table_ready_o,
  output logic [31:0] cu_hw_tiles_o32,cu_hw_contexts_o32,cu_hw_instances_o32,
  output logic [CONTEXT_COUNT-1:0] cu_final_valid_o,
  output logic [CONTEXT_COUNT*448-1:0] cu_final_key_o,
`endif
`ifdef CN_VME_NATIVE
  // C048 VME attach fact (bp_vme_attach, authenticated by the trusted
  // extension against this same setup identity BEFORE the first tick),
  // presented by the host on the SAME setup beat. Only a CN_VME_NATIVE
  // build has the extension client that can drive it.
  input  logic         setup_vme_required_i,
`endif

  // ---- install ack handle sideband (actual install_service output, held) ----
  output logic         program_handle_valid_o,
  output logic [63:0]  program_handle_o64,

`ifdef VERILATOR
  // Test-only T-09 response latency. Zero is a combinational passthrough.
  input logic [31:0] t09_hold_load_cycles_i,
  // C041 test-only store-completion latency on the Core's storeComplete stream
  // (the storeComplete tap below). Zero is a combinational passthrough.
  input logic [31:0] store_completion_delay_cycles_i,
  // C041 T-11 test-only issue-resource gate at the scalar-helper ingress: the
  // directed hold length in edges and the LFSR seed. Zero length is a
  // combinational passthrough (the production Tile has no such gate).
  input logic [31:0] t11_issue_ready_jitter_cycles_i,
  input logic [31:0] t11_issue_ready_jitter_seed_i,
`endif
  // ---- native retirement stream: 16 slots x 512 bits (16 LE u32 words) ----
  output logic [15:0]    retire_valid_o,
  output logic [8191:0]  retire_records_o
`ifdef CN_VME_NATIVE
  ,
  // ---- C048 native VME: trusted policy stream (C045; identity-bound) ----
  input  logic          policy_load_valid_i,
  output logic          policy_load_ready_o,
  input  logic [63:0]   load_program_id_i,
  input  logic [63:0]   load_version_i,
  input  logic [255:0]  load_package_hash_i,
  input  logic [63:0]   load_program_epoch_i,
  input  logic [63:0]   load_slot_addr_i,
  input  logic [63:0]   policy_load_word_i,

  // ---- C048 native VME: sealed asm ranges (text-relative half-open) ----
  input  logic          range_load_valid_i,
  output logic          range_load_ready_o,
  input  logic [63:0]   range_load_program_id_i,
  input  logic [63:0]   range_load_version_i,
  input  logic [255:0]  range_load_package_hash_i,
  input  logic [63:0]   range_load_program_epoch_i,
  input  logic [63:0]   range_load_slot_addr_i,
  input  logic [31:0]   range_load_count_i,
  input  logic [63:0]   range_begin_i,
  input  logic [63:0]   range_end_i,
  input  logic          range_first_i,
  input  logic          range_last_i,
  output logic [PROG_SLOTS-1:0] vme_policy_active_o,
  output logic [PROG_SLOTS-1:0] vme_range_active_o,

  // One observation lane per hardware Context; distinct completions can share an edge.
  output logic [CONTEXT_COUNT-1:0] task_flags_valid_o,
  output logic [CONTEXT_COUNT-1:0] task_flags_vme_valid_o,
  output logic          task_flags_collision_o,
  output logic [15:0]   task_flags_ctx_generation_o [CONTEXT_COUNT],
  output logic [63:0]   task_flags_program_id_o [CONTEXT_COUNT],
  output logic [63:0]   task_flags_program_version_o [CONTEXT_COUNT],
`ifdef CN_CU_EXEC_N1
  output logic [63:0] task_flags_program_epoch_o [CONTEXT_COUNT],
`else
  output logic [31:0]   task_flags_program_epoch_o [CONTEXT_COUNT],
`endif
  output logic [63:0]   task_flags_slot_address_o [CONTEXT_COUNT],
  output logic [4:0]    task_flags_rvv_fflags_o [CONTEXT_COUNT],
  output logic [CONTEXT_COUNT-1:0] task_flags_rvv_vxsat_o,
  output logic [4:0]    task_flags_vme_fflags_o [CONTEXT_COUNT],
  output logic [CONTEXT_COUNT-1:0] task_flags_task_valid_o,
  output logic [63:0]   task_flags_task_launch_generation_o [CONTEXT_COUNT],
  output logic [63:0]   task_flags_task_root_launch_generation_o [CONTEXT_COUNT],
  output logic [63:0]   task_flags_task_dispatch_ordinal_o [CONTEXT_COUNT],
  output logic [63:0]   task_flags_task_task_id_o [CONTEXT_COUNT],
  output logic [63:0]   task_flags_task_context_handle_o [CONTEXT_COUNT]
`endif
);

`ifdef CN_CU_EXEC_N1
  localparam int unsigned LC_DESC_SLOTS=32, MFE_LOCAL_BYTES=31744, MFE_BINDINGS=CONTEXT_COUNT*LC_DESC_SLOTS;
  logic cu_comp_stored,cu_comp_refused,cu_comp_collision;
  logic cu_abort_sent,cu_abort_ready;
  logic [CONTEXT_COUNT-1:0] cu_stop_seen,cu_fail_stop,cu_old_terminal,cu_w6_live,cu_ledger_mfe;
  logic [CONTEXT_COUNT-1:0] cu_end_drained;
  logic [CONTEXT_COUNT-1:0] cu_late_closed,cu_drained,cu_finish_ok,cu_reuse_ok;
`ifdef CN_CU_V4_EXEC
  logic [CONTEXT_COUNT-1:0]       cu_v4_lu_fire, cu_v4_lu_locked;
  logic [CONTEXT_COUNT-1:0][63:0] cu_v4_lu_phase_gen;
  logic [CONTEXT_COUNT-1:0][1:0]  cu_v4_lu_pairs;
  logic [CONTEXT_COUNT-1:0][31:0] cu_v4_lsu_outstanding;
`endif
  logic [CONTEXT_COUNT-1:0] cu_owner_idle,cu_operands_closed;
`ifdef CN_CU_MULTI
  localparam int CU_INSTANCES=`CN_CU_INSTANCES;
  logic [2:0] cu_instance_count,cu_helper_kind;
  logic [1:0] cu_pending,cu_intervene,cu_selected_group;
  logic [1:0][4:0] cu_late_delta;
  logic [1:0][31:0] cu_late_count;
  logic [1:0][7:0] cu_matrix_count;
  logic [1:0] cu_isolate_fire;
  logic [1:0][63:0] cu_isolate_tag;
  logic [1:0][4:0] cu_selected_row;
  logic [7:0] cu_phy_route;
  logic [1:0] cu_phy_bank;
  logic [1:0][31:0] cu_phy_txn;
  logic cu_release_valid;
  logic [31:0] cu_release_txn;
  logic [1:0] cu_stream,cu_half_busy;
  logic [1:0][5:0] cu_selected_block;
  logic [1:0][63:0] cu_phase_id;
  logic [1:0][1:0][3:0] cu_mapping;
  logic [1:0][31:0] cu_consumed;
  logic [3:0] cu_operand_busy,cu_fill_route;
  logic cu_fill_ready,cu_fill_stall,cu_fill_fault,cu_fill_ctx,cu_fill_group,cu_fill_side;
  logic [15:0] cu_fill_gen;
  logic [63:0] cu_fill_phase;
  logic [31:0] cu_fill_txn,cu_fill_seq;
  logic [5:0] cu_fill_block;
  logic [4:0] cu_fill_row;
  logic [255:0] cu_fill_data;
  c031_lsu_pkg::owner_t cu_vec_owner;
  logic [3:0] cu_phy_busy,cu_phy_commit_valid,cu_route_reject;
  logic [CONTEXT_COUNT-1:0] cu_vector_quiet,cu_lsu_quiet,cu_scalar_isolate;
  logic [255:0] cu_phy_commit_tag;
  logic [15:0] cu_phy_flag_valid;
  logic [1023:0] cu_phy_flag_tag;
  logic [79:0] cu_phy_flag_bits;
  logic [31:0] cu_select_pc;
  logic cu_phy_fault,cu_select_fire;
`ifdef CN_CU_V4_EXEC
  logic [3:0][7:0] cu_v4_arb_filled;
  logic [1:0] cu_v4_arb_hint;
  logic [2:0] cu_v4_arb_obs;
`endif
`else
  localparam int CU_INSTANCES=1;
`ifdef CN_CU_R5_EXEC
  logic [1:0] cu_stream,cu_half_busy;
  logic [1:0][63:0] cu_phase_id;
  logic [1:0][1:0][3:0] cu_mapping;
  logic [1:0][31:0] cu_consumed;
  logic cu_fill_stall,cu_fill_fault;
  c031_lsu_pkg::owner_t cu_vec_owner;
`ifdef CN_CU_V4_EXEC
  logic [3:0] cu_v4_n1_valid,cu_v4_n1_bank;
  logic [127:0] cu_v4_n1_txn;
  logic cu_v4_n1_rel_valid,cu_v4_n1_fault;
  logic [31:0] cu_v4_n1_rel_txn;
  logic [1:0][4:0] cu_late_delta;
  logic [1:0][31:0] cu_late_count;
  logic [1:0][7:0] cu_matrix_count;
  logic [1:0] cu_isolate_fire;
  logic [1:0][63:0] cu_isolate_tag;
`endif
`endif
`endif
  logic [127:0] cu_phy_e2_pc,cu_phy_drain_row;
`ifdef CN_CU_V4_EXEC
  logic [1:0][9:0] cu_v4_first_group;
  logic [1:0][9:0] cu_v4_store_chain_busy, cu_v4_ing_chain_busy, cu_v4_chain_operand_busy;
  logic [3:0][31:0] cu_v4_e2_txn;
  logic [CONTEXT_COUNT-1:0][31:0] cu_v4_end_query_txn;
  logic [CONTEXT_COUNT-1:0] cu_v4_chain_settled;
`endif
  localparam int unsigned INSTALL_EPOCH_BITS=64;
  logic [PROG_SLOTS-1:0] cu_active_cam;
  logic [PROG_SLOTS-1:0][31:0] cu_frame_bytes,cu_stack_tops;
  logic [PROG_SLOTS-1:0][5:0] cu_binding_counts;
`ifdef CN_CU_R5_EXEC
  logic [PROG_SLOTS-1:0][31:0] cu_stack_lows;
  logic [PROG_SLOTS-1:0][5:0] cu_op_counts,cu_view_counts;
  logic [PROG_SLOTS-1:0][3:0] cu_chain_counts;
  logic [PROG_SLOTS-1:0] cu_slot_supported;
  logic [1:0] cu_frame_valid;
  logic [1:0][1:0] cu_store_valid,cu_store_hold;
  logic [1:0][1:0][15:0] cu_store_gen;
  logic [1:0][1:0][31:0] cu_store_addr,cu_store_mask;
`ifdef CN_CU_V4_EXEC
  logic [1:0][1:0][31:0] cu_v4_store_seq;
  logic [CONTEXT_COUNT-1:0] cu_v4_s_vis_valid_u, cu_v4_v_vis_valid_u;
  logic [15:0] cu_v4_s_vis_gen_u [CONTEXT_COUNT];
  logic [31:0] cu_v4_s_vis_pc_u [CONTEXT_COUNT];
  logic [31:0] cu_v4_s_vis_addr_u [CONTEXT_COUNT];
  logic [2:0]  cu_v4_s_vis_bc_u [CONTEXT_COUNT];
  logic [15:0] cu_v4_v_vis_gen_u [CONTEXT_COUNT];
  logic [31:0] cu_v4_v_vis_pc_u [CONTEXT_COUNT];
  logic [31:0] cu_v4_v_vis_addr_u [CONTEXT_COUNT];
  logic [31:0] cu_v4_v_vis_mask_u [CONTEXT_COUNT];
  logic [1:0] cu_v4_s_vis_valid, cu_v4_v_vis_valid;
  logic [1:0][15:0] cu_v4_s_vis_gen, cu_v4_v_vis_gen;
  logic [1:0][31:0] cu_v4_s_vis_pc, cu_v4_s_vis_addr;
  logic [1:0][2:0]  cu_v4_s_vis_bc;
  logic [1:0][31:0] cu_v4_v_vis_pc, cu_v4_v_vis_addr, cu_v4_v_vis_mask;
  for (genvar v4c_vis = 0; v4c_vis < CONTEXT_COUNT; v4c_vis++) begin : g_v4_vis_pack
    assign cu_v4_s_vis_valid[v4c_vis] = cu_v4_s_vis_valid_u[v4c_vis];
    assign cu_v4_s_vis_gen[v4c_vis]   = cu_v4_s_vis_gen_u[v4c_vis];
    assign cu_v4_s_vis_pc[v4c_vis]    = cu_v4_s_vis_pc_u[v4c_vis];
    assign cu_v4_s_vis_addr[v4c_vis]  = cu_v4_s_vis_addr_u[v4c_vis];
    assign cu_v4_s_vis_bc[v4c_vis]    = cu_v4_s_vis_bc_u[v4c_vis];
    assign cu_v4_v_vis_valid[v4c_vis] = cu_v4_v_vis_valid_u[v4c_vis];
    assign cu_v4_v_vis_gen[v4c_vis]   = cu_v4_v_vis_gen_u[v4c_vis];
    assign cu_v4_v_vis_pc[v4c_vis]    = cu_v4_v_vis_pc_u[v4c_vis];
    assign cu_v4_v_vis_addr[v4c_vis]  = cu_v4_v_vis_addr_u[v4c_vis];
    assign cu_v4_v_vis_mask[v4c_vis]  = cu_v4_v_vis_mask_u[v4c_vis];
  end
`endif
  logic [3:0] cu_r5_reject;
  logic [3:0][7:0] cu_r5_vl;
  cu_r5_slice_pkg::supply_t cu_supply;
  cu_r5_slice_pkg::reply_t cu_reply;
  initial begin
    assert($bits(cu_supply)==1778 && $bits(cu_reply)==9)
      else $fatal(1,"R5 internal Chisel supply port layout");
  end
`endif
  logic [31:0] cu_helper_pc;
  logic [CONTEXT_COUNT-1:0] cu_live,cu_outstanding,cu_chain_active,cu_engine_closed,cu_legacy_eligible;
  logic [2*CONTEXT_COUNT-1:0] cu_early_live,cu_early_known;
  logic [64*CONTEXT_COUNT-1:0] cu_early_start,cu_early_len;
  logic cu_alloc_valid,cu_alloc_can,cu_wait_valid,cu_comp_valid,cu_desc_valid,cu_cancel_valid,cu_term_ready;
  event_key_t cu_alloc_key,cu_wait_key;
  context_key_t [CONTEXT_COUNT-1:0] cu_cancel_ctx;
  logic [1:0] cu_alloc_kind;
  c033_event_pkg::completion_t cu_comp;
  mfe_desc_t cu_desc; logic [31:0] cu_cancel_txn;
  logic cu_issue_ready,cu_issue_fault,cu_legacy_pass,cu_legacy_ready,cu_legacy_fault,cu_stale_terminal,cu_table_fault;
  logic [2:0] cu_issue_rsp,cu_legacy_rsp;
  logic [63:0] cu_legacy_fault_code,cu_legacy_fault_opseq;
  logic cu_vheld,cu_vwrite;
  logic [31:0] cu_vctx,cu_vaddr,cu_vbytes;
  logic [3:0] cu_legacy_fault_abi;logic [11:0] cu_legacy_fault_csr;
`elsif CN_VME_NATIVE
  localparam int unsigned LC_DESC_SLOTS = 4;
  localparam int unsigned MFE_LOCAL_BYTES = 4096;
  // Every live native Task retains its external view bindings until retirement.
  // Two three-view matrix Tasks cannot both reach entry in a four-entry table.
  localparam int unsigned MFE_BINDINGS = CONTEXT_COUNT * LC_DESC_SLOTS;
`else
  localparam int unsigned LC_DESC_SLOTS = 2;
  localparam int unsigned MFE_LOCAL_BYTES = 2048;
  localparam int unsigned MFE_BINDINGS = 4;
`endif
`ifndef CN_CU_EXEC_N1
  localparam int unsigned INSTALL_EPOCH_BITS=32;
`endif
  // frozen generated-header CSR constant widths; repo-convention waiver.
  // Included inside the module scope like every other endpoint module, so
  // compilation-unit leakage is never load-bearing here.
  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

  // ==================================================================
  // channel slices
  // ==================================================================
  function automatic logic [4:0] cw(input logic [24:0] f, input int c);
    return f[c*5 +: 5];
  endfunction
  function automatic logic [1087:0] cf(input logic [5439:0] f, input int c);
    return f[c*1088 +: 1088];
  endfunction

  logic [63:0] posedge_q;
  assign posedge_count = posedge_q;
  logic [63:0] dbg_w0_q;
  assign dbg_last_g2t_word0_64 = dbg_w0_q;
  logic [31:0] fatal_q;
  assign fatal_code = fatal_q;

  // ==================================================================
  // install path: program_bridge <-> install_service <-> l1_program_port
  // ==================================================================
  logic        pb_is_g2t_valid, pb_is_g2t_ready;
  logic [63:0] pb_is_g2t_word;
  logic        pb_is_t2g_valid, pb_is_t2g_ready;
  logic [63:0] pb_is_t2g_word;
  logic        pb_t2g_valid, pb_t2g_ready;
  logic [4:0]  pb_t2g_words;
  logic [1087:0] pb_t2g_frame;
  logic        is_ack_handle_valid;
  logic [63:0] is_ack_handle;
  logic [PROG_SLOTS-1:0] ident_valid;
  logic [PROG_SLOTS*64-1:0]   ident_pid, ident_ver, ident_epoch, ident_addr;
  logic [PROG_SLOTS*256-1:0]  ident_hash;
`ifdef CN_CU_V4_EXEC
  logic                  ep_invalidate_valid;
  logic                  is_reset_inv_ready, pb_reset_inv_ready;
  logic [PROG_SLOTS-1:0] is_reset_inv_slot;
  logic                  ep_reset_resume_fire;
  logic                  ep_reset_req_reject, ep_cancel_fault;
  logic                  ev_wire_comp_refused;
  logic [63:0]           mb_stale_rsp_w;
  logic [63:0]           v4_reset_req_rejects_q, v4_wire_ev_refused_q, v4_cancel_faults_q;
  wire ep_invalidate_fire =
      cu_exec_session_i && ep_invalidate_valid && is_reset_inv_ready && pb_reset_inv_ready;
  assign cu_v4_stale_mem_rsps_o    = mb_stale_rsp_w;
  assign cu_v4_reset_req_rejects_o = v4_reset_req_rejects_q;
  assign cu_v4_wire_ev_refused_o   = v4_wire_ev_refused_q;
  assign cu_v4_cancel_faults_o     = v4_cancel_faults_q;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      v4_reset_req_rejects_q <= 64'd0;
      v4_wire_ev_refused_q   <= 64'd0;
      v4_cancel_faults_q     <= 64'd0;
    end else begin
      if (ep_reset_req_reject)  v4_reset_req_rejects_q <= v4_reset_req_rejects_q + 64'd1;
      if (ev_wire_comp_refused) v4_wire_ev_refused_q   <= v4_wire_ev_refused_q + 64'd1;
      if (ep_cancel_fault)      v4_cancel_faults_q     <= v4_cancel_faults_q + 64'd1;
    end
  end
`endif

  program_bridge #(
    .SLOTS(PROG_SLOTS), .SLOT_BYTES(SLOT_BYTES)
  ) u_prog_bridge (
    .clk, .rst_n,
    .g2t_valid_i(g2t_valid[2]), .g2t_ready_o(g2t_ready[2]),
    .g2t_words_i(cw(g2t_words_flat, 2)), .g2t_frame_i(cf(g2t_frame_flat, 2)),
    .t2g_valid_o(pb_t2g_valid), .t2g_ready_i(pb_t2g_ready),
    .t2g_words_o(pb_t2g_words), .t2g_frame_o(pb_t2g_frame),
    .is_g2t_valid_o(pb_is_g2t_valid), .is_g2t_ready_i(pb_is_g2t_ready),
    .is_g2t_word_o(pb_is_g2t_word),
    .is_t2g_valid_i(pb_is_t2g_valid), .is_t2g_ready_o(pb_is_t2g_ready),
    .is_t2g_word_i(pb_is_t2g_word),
    .ack_handle_valid_i(is_ack_handle_valid), .ack_handle_i(is_ack_handle),
    .program_handle_valid_o(program_handle_valid_o), .program_handle_o(program_handle_o64),
    .slot_ident_valid_o(ident_valid), .slot_ident_pid_o(ident_pid),
    .slot_ident_ver_o(ident_ver), .slot_ident_hash_o(ident_hash),
    .slot_ident_epoch_o(ident_epoch), .slot_ident_addr_o(ident_addr),
`ifdef CN_CU_V4_EXEC
    .reset_invalidate_i(ep_invalidate_fire),
    .reset_inv_ready_o(pb_reset_inv_ready),
`endif
    .invariant_error_o()
  );

  // install_service <-> l1_program_port install channel
  logic        ins_valid, ins_ready;
  logic [31:0] ins_addr, ins_data;
  logic [3:0]  ins_be;
  logic [7:0]  ins_prog_id;
  logic [INSTALL_EPOCH_BITS-1:0] ins_epoch;
  logic        ins_rsp_valid, ins_rsp_ready;
  logic [2:0]  ins_rsp_code;
  logic [7:0]  ins_rsp_prog_id;
  logic [INSTALL_EPOCH_BITS-1:0] ins_rsp_epoch;
  logic        is_exec_inc, is_exec_dec;
  logic [7:0]  is_exec_prog;
  logic [INSTALL_EPOCH_BITS-1:0] is_exec_epoch;
  logic [31:0] is_fetch_addr;
  logic        is_fetch_allow;
  logic [PROG_SLOTS-1:0] is_resident, is_ready, is_slot_valid;
  logic        is_fault;
  logic [63:0] is_fault_code;

  install_service #(
    .SLOTS(PROG_SLOTS), .SLOT_BYTES(SLOT_BYTES), .SRAM_BYTES(SRAM_BYTES),
    .SETUP_SLOTS(8), .WORD_BYTES(4), .LINE_BYTES(32), .PROG_ID_W(8), .EPOCH_W(INSTALL_EPOCH_BITS)
  ) u_install (
    .clk, .rst_n,
    .setup_valid_i(setup_valid_i), .setup_ready_o(setup_ready_o),
    .setup_program_id_i(setup_program_id_i64), .setup_version_i(setup_version_i64),
    .setup_package_hash_i(setup_package_hash_i256),
    .setup_program_epoch_i(setup_program_epoch_i64),
    .setup_slot_i(setup_slot_i64), .setup_text_base_i(setup_text_base_i64),
    .setup_text_len_i(setup_text_len_i64), .setup_text_digest_i(setup_text_digest_i256),
    .g2t_valid_i(pb_is_g2t_valid), .g2t_ready_o(pb_is_g2t_ready),
    .g2t_word_i(pb_is_g2t_word),
    .t2g_valid_o(pb_is_t2g_valid), .t2g_ready_i(pb_is_t2g_ready),
    .t2g_word_o(pb_is_t2g_word),
    .ack_handle_valid_o(is_ack_handle_valid), .ack_handle_o(is_ack_handle),
    .ins_valid_o(ins_valid), .ins_ready_i(ins_ready),
    .ins_addr_o(ins_addr), .ins_data_o(ins_data), .ins_be_o(ins_be),
    .ins_prog_id_o(ins_prog_id), .ins_epoch_o(ins_epoch),
    .ins_rsp_valid_i(ins_rsp_valid), .ins_rsp_ready_o(ins_rsp_ready),
    .ins_rsp_code_i(ins_rsp_code), .ins_rsp_prog_id_i(ins_rsp_prog_id),
    .ins_rsp_epoch_i(ins_rsp_epoch),
    .exec_ref_inc_i(is_exec_inc), .exec_ref_dec_i(is_exec_dec),
    .exec_ref_prog_id_i(is_exec_prog), .exec_ref_epoch_i(is_exec_epoch),
    .fetch_addr_i(is_fetch_addr), .fetch_allow_o(is_fetch_allow),
    .state_o(), .resident_o(is_resident), .ready_o(is_ready),
    .slot_valid_o(is_slot_valid),
    .fault_o(is_fault), .fault_seen_o(), .fault_code_o(is_fault_code),
    .read_req_count_o(), .resp_bytes_o(), .ins_beats_o(), .install_count_o(),
    .warm_hit_count_o(), .inv_count_o()
`ifdef CN_CU_V4_EXEC
    ,
    .reset_invalidate_i(ep_invalidate_fire),
    .reset_inv_ready_o(is_reset_inv_ready),
    .reset_inv_slot_o(is_reset_inv_slot),
    .reset_inv_mask_o(cu_v4_inv_epoch_mask_o)
`endif
  );



`ifdef CN_VME_NATIVE
  // ---- pending trusted setup placements (text_base/len by slot ADDRESS) ----
  // Installed as soon as the trusted setup beat is accepted, independent of
  // PROGRAM_READ/resident state, so an early range stream can stage against a
  // real bounded text window without a circular wait. Resolution to a live
  // program slot happens only when that slot's verified identity appears.
  localparam int unsigned VMEPL_SLOTS = 8;
  logic                   vmepl_valid [VMEPL_SLOTS];
  logic [63:0]            vmepl_pid [VMEPL_SLOTS];
  logic [63:0]            vmepl_ver [VMEPL_SLOTS];
  logic [255:0]           vmepl_hash[VMEPL_SLOTS];
  logic [63:0]            vmepl_epoch[VMEPL_SLOTS];
  logic [63:0]            vmepl_slot[VMEPL_SLOTS];
  logic [63:0]            vmepl_base[VMEPL_SLOTS];
  logic [63:0]            vmepl_len [VMEPL_SLOTS];

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      for (int i = 0; i < VMEPL_SLOTS; i++) begin
        vmepl_valid[i] <= 1'b0;
        vmepl_pid[i] <= '0; vmepl_ver[i] <= '0; vmepl_hash[i] <= '0;
        vmepl_epoch[i] <= '0; vmepl_slot[i] <= '0;
        vmepl_base[i] <= '0; vmepl_len[i] <= '0;
      end
    end else if (setup_valid_i && setup_ready_o) begin
      for (int i = 0; i < VMEPL_SLOTS; i++) begin
        if (vmepl_valid[i] &&
            vmepl_pid[i] == setup_program_id_i64 &&
            vmepl_ver[i] == setup_version_i64 &&
            vmepl_hash[i] == setup_package_hash_i256 &&
            vmepl_epoch[i] == setup_program_epoch_i64 &&
            vmepl_slot[i] == setup_slot_i64) begin
          vmepl_base[i] <= setup_text_base_i64;
          vmepl_len[i]  <= setup_text_len_i64;
        end
      end
      for (int i = 0; i < VMEPL_SLOTS; i++) begin
        if (!vmepl_valid[i]) begin
          vmepl_valid[i] <= 1'b1;
          vmepl_pid[i] <= setup_program_id_i64;
          vmepl_ver[i] <= setup_version_i64;
          vmepl_hash[i] <= setup_package_hash_i256;
          vmepl_epoch[i] <= setup_program_epoch_i64;
          vmepl_slot[i] <= setup_slot_i64;
          vmepl_base[i] <= setup_text_base_i64;
          vmepl_len[i]  <= setup_text_len_i64;
          break;
        end
      end
    end
`ifdef CN_CU_V4_EXEC
    else if (ep_invalidate_fire) begin
      for (int i = 0; i < VMEPL_SLOTS; i++) begin
        if (vmepl_valid[i]) begin
          automatic logic [63:0] pl_slot;
          pl_slot = vmepl_base[i] / 64'(SLOT_BYTES);
          if (pl_slot < 64'(PROG_SLOTS) && is_reset_inv_slot[pl_slot[$clog2(PROG_SLOTS)-1:0]]) begin
            vmepl_epoch[i] <= vmepl_epoch[i] + 64'd1;
          end
        end
      end
    end
`endif
  end

  logic [PROG_SLOTS-1:0] vme_slot_place_valid;
  logic [PROG_SLOTS*64-1:0] vme_slot_text_base, vme_slot_text_len;
  always_comb begin
    vme_slot_place_valid = '0;
    vme_slot_text_base   = '0;
    vme_slot_text_len    = '0;
    for (int s = 0; s < PROG_SLOTS; s++) begin
      for (int i = 0; i < VMEPL_SLOTS; i++) begin
        if (vmepl_valid[i] &&
            ident_valid[s] && is_slot_valid[s] &&
            vmepl_pid[i]   == ident_pid[s*64 +: 64] &&
            vmepl_ver[i]   == ident_ver[s*64 +: 64] &&
            vmepl_hash[i]  == ident_hash[s*256 +: 256] &&
            vmepl_epoch[i] == ident_epoch[s*64 +: 64] &&
            vmepl_slot[i]  == ident_addr[s*64 +: 64]) begin
          vme_slot_place_valid[s] = 1'b1;
          vme_slot_text_base[s*64 +: 64] = vmepl_base[i];
          vme_slot_text_len [s*64 +: 64] = vmepl_len[i];
        end
      end
    end
  end
`else
  logic [PROG_SLOTS-1:0] vme_slot_place_valid;
  logic [PROG_SLOTS*64-1:0] vme_slot_text_base, vme_slot_text_len;
  assign vme_slot_place_valid = '0;
  assign vme_slot_text_base = '0;
  assign vme_slot_text_len = '0;
`endif

  // ==================================================================
  // core wrapper
  // ==================================================================
  logic        core_ibus_valid, core_ibus_ready;
  logic [31:0] core_ibus_addr;
  logic [255:0] core_ibus_rdata;
  logic        core_fkey_valid;
  logic [81:0] core_fkey;
  logic [CONTEXT_COUNT-1:0] core_ctx_accepted, core_program_ready, core_entry_start_valid;
  logic [CONTEXT_COUNT*32-1:0] core_entry_pc;
  logic [CONTEXT_COUNT-1:0] core_advance_gen, core_cancel_valid, core_pending_launch;
  logic [CONTEXT_COUNT-1:0] core_wait_busy, core_region_busy;
  logic [CONTEXT_COUNT-1:0] core_launch_a0_valid;
  logic [31:0] core_launch_a0_data;
  logic [CONTEXT_COUNT*16-1:0] core_cancel_gen, core_park_gen;
  logic [CONTEXT_COUNT-1:0] core_park;
  logic [CONTEXT_COUNT*16-1:0] core_per_ctx_gen;
  logic [CONTEXT_COUNT*64-1:0] core_drained_generation;
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_drain_generation
    assign core_drained_generation[c*64 +: 64] = {48'd0, core_per_ctx_gen[c*16 +: 16]};
  end
  logic [CONTEXT_COUNT-1:0] core_backend_drained, core_tile_quiescent_x;
  logic [CONTEXT_COUNT-1:0] core_task_stop_valid, core_task_retired, core_exec_drained;
  logic [CONTEXT_COUNT*64-1:0] core_task_stop_owner;
`ifdef CN_VME_NATIVE
  // ---- native VME Core exports (wrapper flat names from CoreEmit) ----
  localparam int unsigned VME_N = 4;
  logic [CONTEXT_COUNT-1:0] vme_e1_req, vme_e1_allow, vme_e1_redirect, vme_e1_parked;
  logic [CONTEXT_COUNT*32-1:0] vme_e1_head_seq;
  logic [VME_N-1:0] vme_e2_valid, vme_e2_is_tile;
  logic [VME_N-1:0][CTX_AW-1:0] vme_e2_ctx;
  logic [VME_N-1:0][3:0] vme_e2_op_class;
  logic [VME_N*64-1:0] vme_e2_tag_flat;
  logic [VME_N-1:0] vs_valid, vs_fire, vs_clamp, vs_is_tn, vs_prev_vl_nz;
  logic [VME_N*4-1:0] vs_op_class, vs_tile_idx;
  logic [VME_N*2-1:0] vs_seed_kind;
  logic [VME_N*3-1:0] vs_frm;
  logic [VME_N*32-1:0] vs_vtype, vs_mtype, vs_pc;
  logic [VME_N*16-1:0] vs_ctx_gen;
  logic [15:0] e1_snap_vl;
  logic [63:0] e1_snap_vtype, e1_snap_mtype;
  logic [VME_N-1:0][CTX_AW-1:0] vs_ctx;
  logic [VME_N-1:0][63:0] vs_robtag;
  logic [VME_N*64-1:0] vs_rob_tag_flat;
  logic [VME_N-1:0] vme_mode_reject;
  logic [VME_N-1:0] rvv_fl_valid, rvv_fl_owner, zvt_fl_valid, zvt_fl_owner;
  logic [VME_N*64-1:0] rvv_fl_tag_flat, zvt_fl_tag_flat;
  logic [VME_N*5-1:0] rvv_fl_fflags, zvt_fl_fflags;
  logic [VME_N-1:0] rvv_fl_vxsat;
  logic [CONTEXT_COUNT*5-1:0] cn_ctx_fflags, cn_ctx_zvt_fflags;
  logic [CONTEXT_COUNT-1:0] cn_ctx_vxsat;
  logic zvt_compute_done, zvt_state_committed, zvt_busy, zvt_mode_fault, vme_lsu_owner_err;
  logic [63:0] zvt_state_committed_tag;
  logic zvt_vme_rt_valid;
  logic [63:0] zvt_vme_rt_tag;
  logic [CTX_AW-1:0] zvt_mode_fault_owner;
  logic [63:0] zvt_mode_fault_tag;
  logic [CONTEXT_COUNT-1:0] decl_valid;
  logic [CONTEXT_COUNT*3-1:0] decl_kind;
  logic [CONTEXT_COUNT*8-1:0] decl_chain;
  logic [CONTEXT_COUNT*32-1:0] decl_pc, decl_owner_seq;
  logic [CONTEXT_COUNT*16-1:0] decl_owner_gen;
  logic [CONTEXT_COUNT*8-1:0] decl_owner_subop;
  logic [CONTEXT_COUNT-1:0] decl_owner_slot;
  logic [31:0] dbus_owner_slot, dbus_owner_seq;
  logic [15:0] dbus_owner_gen;
  logic [7:0] dbus_owner_subop;
  // real vector DBus + per-Context vector channel
  logic        vdbus_valid, vdbus_ready, vdbus_write;
  logic [31:0] vdbus_pc, vdbus_addr, vdbus_wmask;
  logic [5:0]  vdbus_size;
  logic [255:0] vdbus_wdata, vdbus_rdata;
  c031_lsu_pkg::owner_t vdbus_owner;
  logic [CONTEXT_COUNT-1:0] vec_valid, vec_ready, vec_rsp_valid, vec_rsp_ready;
  vec_request_t  vec_req  [CONTEXT_COUNT];
  vec_response_t vec_rsp  [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] vec_cancel, vec_outstanding, vec_drain;
  logic [CONTEXT_COUNT-1:0] vec_err_valid, vec_err_ready, vec_bridge_inv;
  logic [3:0] vec_err_code [CONTEXT_COUNT];
  c031_lsu_pkg::owner_t vec_err_owner [CONTEXT_COUNT];
  // native mover hand-off
  logic        mv_desc_valid, mv_desc_ready;
  mfe_desc_t   mv_desc;
  logic        mv_term_ready, mfe_term_fire_w;
  logic [CONTEXT_COUNT-1:0] mv_inputs_ready, mv_output_ready;
  logic [CONTEXT_COUNT*2-1:0] mv_input_done;
  logic [CONTEXT_COUNT-1:0] mv_busy, mv_work_pending, mv_fault, mv_cancelled;
  logic [CONTEXT_COUNT*3-1:0] mv_outstanding;
  logic [CONTEXT_COUNT*4-1:0] mv_state;
  logic        mv_cancel_valid; logic [31:0] mv_cancel_txn;
  logic [CONTEXT_COUNT-1:0] mv_phase_valid, mv_phase_ready, mv_phase_dir;
  owner_t [CONTEXT_COUNT-1:0] mv_phase_owner;
  logic [CONTEXT_COUNT-1:0] final_store_visible_q, entry_start_pending_q;
  logic [CONTEXT_COUNT-1:0] entry_start_gated_w;
  logic        mfe_desc_mux_valid, mfe_desc_mux_ready;
  logic [CONTEXT_COUNT-1:0] ep_launch_pending;
  mfe_desc_t   mfe_desc_mux;
  logic        lc_desc_fire;
  logic        desc_arb_q;
  logic        final_store_pending_q [CONTEXT_COUNT];
  logic [31:0] lc_mfe_txn, lc_mfe_bid, lc_mfe_bgen, lc_mfe_boff, lc_mfe_loff, lc_mfe_bytes;
  logic        lc_desc_dir_in;
  logic [15:0] lsu_cancel_gen [CONTEXT_COUNT];
  always_comb for (int c = 0; c < CONTEXT_COUNT; c++)
    lsu_cancel_gen[c] = core_per_ctx_gen[c*16 +: 16];
  // engine status
  logic [CONTEXT_COUNT-1:0] native_region_busy, native_region_ended;
  logic [CONTEXT_COUNT-1:0][2:0] native_lease_phase;
  logic [CONTEXT_COUNT-1:0] native_lease_fault, native_lease_fault_valid;
  logic [CONTEXT_COUNT-1:0][4:0] native_lease_fault_code;
  logic [CONTEXT_COUNT-1:0] native_df_fault_pulse, native_df_failed;
  logic [CONTEXT_COUNT-1:0][5:0] native_df_fault_code;
  logic [CONTEXT_COUNT-1:0][3:0] native_df_fault_group;
  logic [CONTEXT_COUNT-1:0][31:0] native_df_fault_op_seq;
  logic native_engine_fault;
  logic [7:0] native_engine_fault_code;
  logic [CONTEXT_COUNT-1:0] sn_valid, sn_ok, sn_vme_valid;
  logic [CONTEXT_COUNT-1:0][15:0] sn_gen;
  logic [CONTEXT_COUNT-1:0][63:0] sn_pid, sn_ver, sn_slot;
  logic [CONTEXT_COUNT-1:0][31:0] sn_epoch;
  logic [CONTEXT_COUNT-1:0][4:0] sn_rvv, sn_vme;
  logic [CONTEXT_COUNT-1:0] task_end_valid_w, task_end_ok_w;
  logic [CONTEXT_COUNT-1:0][63:0] e1_snap64;
  localparam int unsigned RV_RET_LANES = CONTEXT_COUNT*RETIRE_LANES;
  logic [RV_RET_LANES-1:0] rv_ret_valid, rv_ret_vtmv;
  logic [RV_RET_LANES-1:0][CTX_AW-1:0] rv_ret_ctx;
  logic [RV_RET_LANES-1:0][15:0] rv_ret_gen;
  logic [RV_RET_LANES-1:0][31:0] rv_ret_seq;
  always_comb for (int c = 0; c < CONTEXT_COUNT; c++)
    e1_snap64[c] = {e1_snap_mtype[c*32 +: 32], e1_snap_vl[c*8 +: 8], 24'd0};
  logic [CONTEXT_COUNT-1:0] sn_xs;
`endif
  // helper handshake: nx_issue_* is the Core's side, hx_adp_* the adapter's
  // side. Outside VERILATOR they are the same net; under VERILATOR the C041 T-11
  // test-only gate (after u_core, below) sits between them and is a
  // combinational passthrough while t11_issue_ready_jitter_cycles_i is zero.
  logic        nx_issue_valid, nx_issue_ready;
  logic        hx_adp_valid, hx_adp_ready;
  logic [31:0] nx_instr, nx_rs1;
  logic [31:0] nx_owner_op_seq;
  logic [15:0] nx_owner_ctx_gen;
  logic [7:0]  nx_owner_subop;
  logic        nx_owner_ctx_slot;
  logic [2:0]  nx_rsp;
`ifdef CN_CU_EXEC_N1
  // W2 selects one instruction head. Merge its two disjoint carrier decoders BEFORE the
  // existing T11 valid/ready gate, retaining the owner and operand from the selected lane.
  logic old_valid,old_ctx,new_valid,new_ctx;
  logic [31:0] old_inst,old_rs,old_seq,new_inst,new_rs,new_seq;
  logic [15:0] old_gen,new_gen; logic [7:0] old_sub,new_sub;
  wire new_head=cu_exec_session_i && new_valid;
  assign nx_issue_valid=new_head || old_valid;
  assign {nx_instr,nx_rs1,nx_owner_op_seq,nx_owner_ctx_gen,nx_owner_subop,nx_owner_ctx_slot}=
    new_head ? {new_inst,new_rs,new_seq,new_gen,new_sub,new_ctx} : {old_inst,old_rs,old_seq,old_gen,old_sub,old_ctx};
`endif
  // nx_owner_ready_phys: the per-kind readiness probes; nx_owner_ready: the
  // bits the Core is given (the same outside VERILATOR).
  logic [3:0]  nx_owner_ready, nx_owner_ready_phys;
`ifndef VERILATOR
  assign hx_adp_valid   = nx_issue_valid;
  assign nx_issue_ready = hx_adp_ready;
  assign nx_owner_ready = nx_owner_ready_phys;
`endif
  // scalar memory channels (per context): flattened struct member bundles
  logic [CONTEXT_COUNT-1:0] smem_req_valid, smem_req_ready, smem_rsp_valid, smem_rsp_ready;
  // request members per context
  logic [CONTEXT_COUNT*32-1:0] smem_req_owner_slot, smem_req_owner_seq, smem_req_pc, smem_req_addr, smem_req_data;
  logic [CONTEXT_COUNT*16-1:0] smem_req_owner_gen;
  logic [CONTEXT_COUNT*8-1:0]  smem_req_owner_subop;
  logic [CONTEXT_COUNT*5-1:0]  smem_req_rd;
  logic [CONTEXT_COUNT*3-1:0]  smem_req_bc;
  logic [CONTEXT_COUNT-1:0]    smem_req_write, smem_req_uload, smem_req_flt, smem_req_fence;
  logic [CONTEXT_COUNT*32-1:0] smem_rsp_owner_slot, smem_rsp_owner_seq, smem_rsp_pc, smem_rsp_data;
  logic [CONTEXT_COUNT*16-1:0] smem_rsp_owner_gen;
  logic [CONTEXT_COUNT*8-1:0]  smem_rsp_owner_subop;
  logic [CONTEXT_COUNT*5-1:0]  smem_rsp_rd;
  logic [CONTEXT_COUNT-1:0]    smem_rsp_write, smem_rsp_flt;
  logic [CONTEXT_COUNT*2-1:0]  smem_rsp_final;
  logic [CONTEXT_COUNT*4-1:0]  smem_rsp_err;

  // ==================================================================
  // C041 storeComplete tap: the Core's real LSU storeComplete (source) and
  // the retirement partition bank's storeComplete (sink), cut into uniform
  // Core-boundary ports by gen_core_store_tap.py. Outside VERILATOR builds
  // the sink is the plain wire of the source, exactly the emitted connection.
  // ==================================================================
  logic        core_sc_src_valid, core_sc_sink_valid;
  logic        core_sc_src_ctx_slot, core_sc_sink_ctx_slot;
  logic [15:0] core_sc_src_ctx_generation, core_sc_sink_ctx_generation;
  logic [31:0] core_sc_src_owner_op_seq, core_sc_sink_owner_op_seq;
  logic [2:0]  core_sc_src_carried;
  // Scalar proof owner fields are always driven by the Core tap.
  assign core_sc_src_carried = 3'b111;
`ifdef VERILATOR
  // Test-only store-completion latency: an exact fixed-latency pipeline on the
  // single storeComplete stream. A pulse on the source at edge S leaves the
  // sink at edge S + store_completion_delay_cycles_i — never blocked (the
  // retirement bank registers every pulse and never backpressures), never
  // dropped, never reordered — with the emission's own tag fields verbatim.
  // Zero is a combinational passthrough. The full owner of the COMPLETED
  // transport response the pulse settles rides along for the probe only; it
  // drives nothing.
  localparam int unsigned SC_DELAY_MAX = 1024;
  typedef struct packed {
    logic        valid;
    logic        ctx_slot;
    logic [15:0] ctx_generation;
    logic [31:0] owner_op_seq;
    logic [31:0] echo_slot;
    logic [15:0] echo_generation;
    logic [31:0] echo_op_seq;
    logic [7:0]  echo_subop;
  } sc_pulse_t;
  sc_pulse_t sc_pipe [SC_DELAY_MAX];
  sc_pulse_t sc_in, sc_out;
  logic [31:0] sc_delay;
  logic [$clog2(SC_DELAY_MAX)-1:0] sc_tap;
  // the Core's acceptance of a COMPLETED store response, per Context channel
  logic [CONTEXT_COUNT-1:0] sc_src_fire;
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_sc_fire
    assign sc_src_fire[c] = smem_rsp_valid[c] && smem_rsp_ready[c] && smem_rsp_write[c] &&
                            (smem_rsp_final[c*2 +: 2] == c031_lsu_pkg::COMPLETED);
  end
  always_comb begin
    sc_in = '0;
    sc_in.valid          = core_sc_src_valid;
    sc_in.ctx_slot       = core_sc_src_ctx_slot;
    sc_in.ctx_generation = core_sc_src_ctx_generation;
    sc_in.owner_op_seq   = core_sc_src_owner_op_seq;
    if (core_sc_src_valid) begin
      automatic int unsigned c = int'(core_sc_src_ctx_slot);
      sc_in.echo_slot       = smem_rsp_owner_slot[c*32 +: 32];
      sc_in.echo_generation = smem_rsp_owner_gen[c*16 +: 16];
      sc_in.echo_op_seq     = smem_rsp_owner_seq[c*32 +: 32];
      sc_in.echo_subop      = smem_rsp_owner_subop[c*8 +: 8];
    end
  end
  assign sc_delay = store_completion_delay_cycles_i;
  assign sc_tap = (sc_delay == 32'd0 || sc_delay > SC_DELAY_MAX) ? '0 : sc_delay - 32'd1;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      for (int i = 0; i < SC_DELAY_MAX; i++) sc_pipe[i] <= '0;
    end else begin
      sc_pipe[0] <= sc_in;
      for (int i = 1; i < SC_DELAY_MAX; i++) sc_pipe[i] <= sc_pipe[i-1];
    end
  end
  assign sc_out = (sc_delay == 32'd0) ? sc_in : sc_pipe[sc_tap];
  assign core_sc_sink_valid          = sc_out.valid;
  assign core_sc_sink_ctx_slot       = sc_out.ctx_slot;
  assign core_sc_sink_ctx_generation = sc_out.ctx_generation;
  assign core_sc_sink_owner_op_seq   = sc_out.owner_op_seq;
`else
  assign core_sc_sink_valid          = core_sc_src_valid;
  assign core_sc_sink_ctx_slot       = core_sc_src_ctx_slot;
  assign core_sc_sink_ctx_generation = core_sc_src_ctx_generation;
  assign core_sc_sink_owner_op_seq   = core_sc_src_owner_op_seq;
`endif

  // retire exports: per context per lane
  logic [CONTEXT_COUNT*RETIRE_LANES-1:0] rt_owner_valid;
  logic [CONTEXT_COUNT*RETIRE_LANES*32-1:0] rt_owner_seq, rt_dbg_pc, rt_dbg_inst, rt_dbg_data;
  logic [CONTEXT_COUNT*RETIRE_LANES*16-1:0] rt_owner_gen;
  logic [CONTEXT_COUNT*RETIRE_LANES*8-1:0] rt_owner_subop;

  logic [CONTEXT_COUNT*RETIRE_LANES*7-1:0] rt_dbg_idx;
  logic [CONTEXT_COUNT*RETIRE_LANES-1:0] rt_dbg_valid, rt_dbg_trap;
  logic [CONTEXT_COUNT*RETIRE_LANES-1:0] rt_delta_valid;
  logic [CONTEXT_COUNT*RETIRE_LANES*8-1:0] rt_delta_packed;  // small flags bundle per lane

  // Flat sidebands of the wrapper boundary whose shapes differ from the
  // grouped internal nets.
  logic [CONTEXT_COUNT*16-1:0] ts_owner_gen_flat;
  logic [CONTEXT_COUNT*32-1:0] ts_owner_seq_flat;
  logic [CONTEXT_COUNT*8-1:0]  ts_owner_subop_flat;
  logic [CONTEXT_COUNT*RETIRE_LANES*5-1:0] rt_delta_fflags;
  logic [CONTEXT_COUNT*RETIRE_LANES-1:0]   rt_delta_vxsat, rt_delta_rff, rt_delta_rvx;
  // Fold the retire flags into the packed 8-bit per-lane bundle consumed by
  // the record assembly below.
  genvar gfp;
  generate for (gfp = 0; gfp < CONTEXT_COUNT*RETIRE_LANES; gfp++) begin : gen_delta_pack
    assign rt_delta_packed[gfp*8 +: 8] = {
      rt_delta_rvx[gfp], rt_delta_rff[gfp], rt_delta_vxsat[gfp], rt_delta_fflags[gfp*5 +: 5]};
  end endgenerate

  // Retire-debug DATA width per Context: the native RVV core's debug
  // `data` field is rvvVlen (128); the scalar cores export xlen (32).
  // The VME wrapper's flat bus is CONTEXT_COUNT*128 with Context c at
  // bit 128*c (see generated/nexus_core_wrap_c2_vme.sv), so a 32-bit
  // stride would fold Context 1's data out of Context 0's zero-extended
  // word (all-zero ctx1 retire data, the nativescalar_c2 dual-context
  // mismatch). The fold selects the LOW 32 bits of each Context's word.
`ifdef CN_VME_NATIVE
  localparam int unsigned DBG_DATA_W = 128;
`else
  localparam int unsigned DBG_DATA_W = 32;
`endif
  // per-instruction-lane retire debug nets; the wrapper exposes one flat bus
  // per lane index (all contexts packed) and the record assembly wants one
  // flat bus per (context, lane), so the fold happens here.
  logic [CONTEXT_COUNT-1:0]      dbgi0_valid, dbgi0_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi0_pc, dbgi0_inst;
  logic [CONTEXT_COUNT*DBG_DATA_W-1:0] dbgi0_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi0_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi1_valid, dbgi1_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi1_pc, dbgi1_inst;
  logic [CONTEXT_COUNT*DBG_DATA_W-1:0] dbgi1_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi1_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi2_valid, dbgi2_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi2_pc, dbgi2_inst;
  logic [CONTEXT_COUNT*DBG_DATA_W-1:0] dbgi2_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi2_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi3_valid, dbgi3_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi3_pc, dbgi3_inst;
  logic [CONTEXT_COUNT*DBG_DATA_W-1:0] dbgi3_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi3_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi4_valid, dbgi4_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi4_pc, dbgi4_inst;
  logic [CONTEXT_COUNT*DBG_DATA_W-1:0] dbgi4_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi4_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi5_valid, dbgi5_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi5_pc, dbgi5_inst;
  logic [CONTEXT_COUNT*DBG_DATA_W-1:0] dbgi5_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi5_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi6_valid, dbgi6_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi6_pc, dbgi6_inst;
  logic [CONTEXT_COUNT*DBG_DATA_W-1:0] dbgi6_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi6_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi7_valid, dbgi7_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi7_pc, dbgi7_inst;
  logic [CONTEXT_COUNT*DBG_DATA_W-1:0] dbgi7_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi7_idx;
  generate for (gfp = 0; gfp < CONTEXT_COUNT; gfp++) begin : gen_dbg_fold
    assign rt_dbg_valid[gfp*RETIRE_LANES+0] = dbgi0_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+0]  = dbgi0_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+0)*32 +: 32]   = dbgi0_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+0)*32 +: 32] = dbgi0_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+0)*32 +: 32] = dbgi0_data[gfp*DBG_DATA_W +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+0)*7 +: 7]    = dbgi0_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+1] = dbgi1_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+1]  = dbgi1_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+1)*32 +: 32]   = dbgi1_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+1)*32 +: 32] = dbgi1_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+1)*32 +: 32] = dbgi1_data[gfp*DBG_DATA_W +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+1)*7 +: 7]    = dbgi1_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+2] = dbgi2_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+2]  = dbgi2_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+2)*32 +: 32]   = dbgi2_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+2)*32 +: 32] = dbgi2_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+2)*32 +: 32] = dbgi2_data[gfp*DBG_DATA_W +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+2)*7 +: 7]    = dbgi2_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+3] = dbgi3_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+3]  = dbgi3_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+3)*32 +: 32]   = dbgi3_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+3)*32 +: 32] = dbgi3_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+3)*32 +: 32] = dbgi3_data[gfp*DBG_DATA_W +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+3)*7 +: 7]    = dbgi3_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+4] = dbgi4_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+4]  = dbgi4_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+4)*32 +: 32]   = dbgi4_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+4)*32 +: 32] = dbgi4_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+4)*32 +: 32] = dbgi4_data[gfp*DBG_DATA_W +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+4)*7 +: 7]    = dbgi4_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+5] = dbgi5_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+5]  = dbgi5_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+5)*32 +: 32]   = dbgi5_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+5)*32 +: 32] = dbgi5_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+5)*32 +: 32] = dbgi5_data[gfp*DBG_DATA_W +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+5)*7 +: 7]    = dbgi5_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+6] = dbgi6_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+6]  = dbgi6_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+6)*32 +: 32]   = dbgi6_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+6)*32 +: 32] = dbgi6_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+6)*32 +: 32] = dbgi6_data[gfp*DBG_DATA_W +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+6)*7 +: 7]    = dbgi6_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+7] = dbgi7_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+7]  = dbgi7_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+7)*32 +: 32]   = dbgi7_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+7)*32 +: 32] = dbgi7_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+7)*32 +: 32] = dbgi7_data[gfp*DBG_DATA_W +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+7)*7 +: 7]    = dbgi7_idx[gfp*7 +: 7];
  end endgenerate

  // Native Core registers use synchronous reset. bp_begin toggles rst_n
  // without a clock: retain reset through the first actual Core edge.
`ifdef CN_VME_NATIVE
  logic core_reset;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) core_reset <= 1'b1;
    else        core_reset <= 1'b0;
  end
`else
  wire core_reset = ~rst_n;
`endif

`ifdef CN_CU_EXEC_N1
  nexus_core_wrap_cu_exec_n1
`elsif CN_VME_NATIVE
  nexus_core_wrap_c2_vme
`elsif NEXUS_CORE_C1
  nexus_core_wrap_c1
`else
  nexus_core_wrap_c2
`endif
  // (the generated wrapper is parameterless: every bus width is baked in by
  // the generator against the emitted core header; the two variants share
  // the port names and differ only in per-Context scaling)
  u_core (
    .clock(clk), .reset(core_reset),
    .io_halted(), .io_fault(), .io_wfi(),
    .io_ibus_valid(core_ibus_valid), .io_ibus_ready(core_ibus_ready),
    .io_ibus_addr(core_ibus_addr),
    .io_ibus_rdata(core_ibus_rdata), .io_ibus_fault_valid(fa_bus_fault_valid),
    .io_ibus_fault_bits_write(1'b0), .io_ibus_fault_bits_addr(fa_bus_fault_addr),
    .io_ibus_fault_bits_epc(core_ibus_addr),
    .io_ctx_ctxSelect(1'b0),
    .io_ctx_issueCtx(core_issue_ctx),
    .io_ctx_staleRfRejected(), .io_ctx_staleRobRejected(),
    .io_ctx_staleCsrRejected(), .io_ctx_tileIssueFreeze(core_tile_freeze),
    .io_ctx_tileQuiescent(), .io_ctx_staleControlRejected(),
    .io_ctx_fetchStaleRejected(),
    .io_ctx_rfDebugAddr(5'd0),
    .io_ctx_launchA0Data(core_launch_a0_data),
`ifdef CN_CU_EXEC_N1
    .io_ctx_cuE2Pc(cu_phy_e2_pc),.io_ctx_cuDrainRow(cu_phy_drain_row),
`ifdef CN_CU_R5_EXEC
    .io_ctx_cuR5Supply(cu_supply),.io_ctx_cuR5Reply(cu_reply),
`else
    .io_ctx_cuR5Supply('0),.io_ctx_cuR5Reply(),
`endif
`ifdef CN_CU_V4_EXEC
    .io_ctx_cuV4FirstGroup(cu_v4_first_group),
    .io_ctx_cuV4StoreChainBusy(cu_v4_store_chain_busy),
`else
    .io_ctx_cuV4FirstGroup(20'd0),
    .io_ctx_cuV4StoreChainBusy(),
`endif
`ifdef CN_CU_MULTI
    .io_ctx_cuRoute(cu_phy_route),.io_ctx_cuPending(cu_pending),.io_ctx_cuCancel(cu_fail_stop),
    .io_ctx_cuBank(cu_phy_bank),.io_ctx_cuTxn(cu_phy_txn),
    .io_ctx_cuReleaseValid(cu_release_valid),.io_ctx_cuReleaseTxn(cu_release_txn),
    .io_ctx_cuStream(cu_stream),.io_ctx_cuGroup(cu_selected_group),
    .io_ctx_cuBlock(cu_selected_block),.io_ctx_cuPhase(cu_phase_id),
    .io_ctx_cuFillRoute(cu_fill_route),.io_ctx_cuFillReady(cu_fill_ready),
    .io_ctx_cuFillCtx(cu_fill_ctx),.io_ctx_cuFillGen(cu_fill_gen),.io_ctx_cuFillPhase(cu_fill_phase),
    .io_ctx_cuFillTxn(cu_fill_txn),.io_ctx_cuFillSeq(cu_fill_seq),.io_ctx_cuFillBlock(cu_fill_block),
    .io_ctx_cuFillGroup(cu_fill_group),.io_ctx_cuFillSide(cu_fill_side),
    .io_ctx_cuFillRow(cu_fill_row),.io_ctx_cuFillData(cu_fill_data),
    .io_ctx_cuOperandBusy(cu_operand_busy),.io_ctx_cuHoldSeq(cu_test_value_i),
    .io_ctx_cuHoldCycles(cu_consume_hold_i),
    .io_ctx_cuVectorQuiet(cu_vector_quiet),.io_ctx_cuLsuQuiet(cu_lsu_quiet),
    .io_ctx_cuScalarIsolate(cu_scalar_isolate),
    .io_ctx_cuBusy(cu_phy_busy),.io_ctx_cuCommitValid(cu_phy_commit_valid),.io_ctx_cuCommitTag(cu_phy_commit_tag),
    .io_ctx_cuFlagValid(cu_phy_flag_valid),.io_ctx_cuFlagTag(cu_phy_flag_tag),.io_ctx_cuFlagBits(cu_phy_flag_bits),
    .io_ctx_cuSelectPc(cu_select_pc),
    .io_ctx_cuIntervene(cu_intervene),.io_ctx_cuInstances(cu_instance_count),.io_ctx_cuFault(cu_phy_fault),
`ifdef CN_CU_V4_EXEC
    .io_ctx_cuV4SupplyFilled(cu_v4_arb_filled),
    .io_ctx_cuV4SupplyHint(cu_v4_arb_hint),
    .io_ctx_cuV4ArbObs(cu_v4_arb_obs),
`else
    .io_ctx_cuV4SupplyFilled(),
    .io_ctx_cuV4SupplyHint(2'd0),
    .io_ctx_cuV4ArbObs(),
`endif
`else
`ifdef CN_CU_V4_EXEC
    .io_ctx_cuV4N1Exec(cu_exec_session_i),.io_ctx_cuV4N1Valid(cu_v4_n1_valid),
    .io_ctx_cuV4N1Bank(cu_v4_n1_bank),.io_ctx_cuV4N1Txn(cu_v4_n1_txn),
    .io_ctx_cuV4N1RelValid(cu_v4_n1_rel_valid),.io_ctx_cuV4N1RelTxn(cu_v4_n1_rel_txn),
    .io_ctx_cuV4N1HoldSeq(cu_test_value_i),.io_ctx_cuV4N1HoldCycles(cu_consume_hold_i),
    .io_ctx_cuV4N1Fault(cu_v4_n1_fault),
`else
    .io_ctx_cuV4N1Exec(1'b0),.io_ctx_cuV4N1Valid(4'd0),
    .io_ctx_cuV4N1Bank(4'd0),.io_ctx_cuV4N1Txn(128'd0),
    .io_ctx_cuV4N1RelValid(1'b0),.io_ctx_cuV4N1RelTxn(32'd0),
    .io_ctx_cuV4N1HoldSeq(32'd0),.io_ctx_cuV4N1HoldCycles(32'd0),
    .io_ctx_cuV4N1Fault(),
`endif
`endif
    .io_cuExec_issue_valid(new_valid),.io_cuExec_issue_ready(new_head && nx_issue_ready),
    .io_cuExec_rsp(new_head ? nx_rsp : RSP_PASS),.io_cuExec_issue_bits_instr(new_inst),
    .io_cuExec_issue_bits_pc(cu_helper_pc),
    .io_cuExec_issue_bits_rs1Operand(new_rs),.io_cuExec_issue_bits_owner_ctx_slot(new_ctx),
    .io_cuExec_issue_bits_owner_ctx_generation(new_gen),.io_cuExec_issue_bits_owner_owner_op_seq(new_seq),
    .io_cuExec_issue_bits_owner_subop_id(new_sub),.io_cuExec_issue_bits_uimm(),
`ifdef CN_CU_MULTI
    .io_cuExec_issue_bits_kind(cu_helper_kind),
`else
    .io_cuExec_issue_bits_kind(),
`endif
    .io_nexus_issue_valid(old_valid),.io_nexus_issue_ready(!new_head && nx_issue_ready),
    .io_nexus_rsp(new_head ? RSP_PASS : nx_rsp),.io_nexus_issue_bits_instr(old_inst),
    .io_nexus_issue_bits_rs1Operand(old_rs),.io_nexus_issue_bits_owner_ctx_slot(old_ctx),
    .io_nexus_issue_bits_owner_ctx_generation(old_gen),.io_nexus_issue_bits_owner_owner_op_seq(old_seq),
    .io_nexus_issue_bits_owner_subop_id(old_sub),
`else
    .io_nexus_issue_ready(nx_issue_ready),
    .io_nexus_issue_valid(nx_issue_valid),
    .io_nexus_issue_bits_instr(nx_instr),
    .io_nexus_issue_bits_rs1Operand(nx_rs1),
    .io_nexus_issue_bits_owner_ctx_slot(nx_owner_ctx_slot),
    .io_nexus_issue_bits_owner_ctx_generation(nx_owner_ctx_gen),
    .io_nexus_issue_bits_owner_owner_op_seq(nx_owner_op_seq),
    .io_nexus_issue_bits_owner_subop_id(nx_owner_subop),
    .io_nexus_rsp(nx_rsp),
`endif
    // packed fetch key, MSB-first exactly as the C030 port expects it:
    // [81]=ctx_slot (zero bit in C1), [80:65]=generation, [64:33]=epoch,
    // [32:1]=reqid, [0] spare zero. fet_key uses [81:1].
    .io_fetchKeyValid(core_fkey_valid),
    .io_fetchKey_ctx_slot(core_fkey[81]),
    .io_fetchKey_ctx_generation(core_fkey[80:65]),
    .io_fetchKey_fetch_epoch(core_fkey[64:33]),
    .io_fetchKey_fetch_reqid(core_fkey[32:1]),
    .io_ctx_advanceGen_flat(core_advance_gen),
    .io_ctx_perCtxGeneration_flat(core_per_ctx_gen),
    .io_ctx_perCtxNextOpSeq_flat(),
    .io_ctx_perCtxRobSpace_flat(),
    .io_ctx_perCtxRobEmpty_flat(),
    .io_ctx_perCtxNRetired_flat(),
    .io_ctx_perCtxTrapRetired_flat(),
    .io_ctx_perCtxPark_flat(core_park),
    .io_ctx_parkGen_flat(core_park_gen),
    .io_ctx_cancelValid_flat(core_cancel_valid),
    .io_ctx_cancelGen_flat(core_cancel_gen),
    .io_ctx_pendingLaunch_flat(core_pending_launch),
    .io_ctx_waitBusy_flat(core_wait_busy),
    .io_ctx_regionBusy_flat(core_region_busy),
    .io_ctx_perCtxParked_flat(),
    .io_ctx_perCtxCancelled_flat(),
    .io_ctx_perCtxBackendDrained_flat(core_backend_drained),
    .io_ctx_ctxAccepted_flat(core_ctx_accepted),
    .io_ctx_programReady_flat(core_program_ready),
`ifdef CN_VME_NATIVE
    .io_ctx_entryStart_valid_flat(entry_start_gated_w),
`else
    .io_ctx_entryStart_valid_flat(core_entry_start_valid),
`endif
    .io_ctx_entryStart_bits_flat(core_entry_pc),
    .io_ctx_perCtxFetchEpoch_flat(),
    .io_ctx_perCtxWaitReason_flat(),
    .io_ctx_perCtxStallCycles_event_flat(),
    .io_ctx_perCtxStallCycles_region_flat(),
    .io_ctx_perCtxStallCycles_fetch_flat(),
    .io_ctx_perCtxStallCycles_csr_flat(),
    .io_ctx_perCtxStallCycles_operand_flat(),
    .io_ctx_perCtxStallCycles_dest_flat(),
    .io_ctx_perCtxStallCycles_engineQueue_flat(),
    .io_ctx_launchA0Valid_flat(core_launch_a0_valid),
    .io_nexus_ownerReady_flat(nx_owner_ready),
    .io_nexus_taskRetStop_valid_flat(core_task_stop_valid),
    .io_nexus_taskRetStop_bits_ctx_slot_flat(),
    .io_nexus_taskRetStop_bits_ctx_generation_flat(ts_owner_gen_flat),
    .io_nexus_taskRetStop_bits_owner_op_seq_flat(ts_owner_seq_flat),
    .io_nexus_taskRetStop_bits_subop_id_flat(ts_owner_subop_flat),
    .io_nexus_taskRetRetired_flat(core_task_retired),
    .io_nexus_execDrained_flat(core_exec_drained),
    .io_scalarMemory_req_ready_flat(smem_req_ready),
    .io_scalarMemory_req_valid_flat(smem_req_valid),
    // request owner slot: the real 32-bit-per-context tag the g_smem
    // adaptation below forwards into the C031 transport owner. Never open:
    // the LSU's per-context ledger matches on this field.
    .io_scalarMemory_req_bits_owner_ctx_slot_flat(smem_req_owner_slot),
    .io_scalarMemory_req_bits_owner_ctx_generation_flat(smem_req_owner_gen),
    .io_scalarMemory_req_bits_owner_owner_op_seq_flat(smem_req_owner_seq),
    .io_scalarMemory_req_bits_owner_subop_id_flat(smem_req_owner_subop),
    .io_scalarMemory_req_bits_pc_flat(smem_req_pc),
    .io_scalarMemory_req_bits_address_flat(smem_req_addr),
    .io_scalarMemory_req_bits_data_flat(smem_req_data),
    .io_scalarMemory_req_bits_rd_flat(smem_req_rd),
    .io_scalarMemory_req_bits_byte_count_flat(smem_req_bc),
    .io_scalarMemory_req_bits_write_flat(smem_req_write),
    .io_scalarMemory_req_bits_unsigned_load_flat(smem_req_uload),
    .io_scalarMemory_req_bits_float_reg_flat(smem_req_flt),
    .io_scalarMemory_req_bits_fence_flat(smem_req_fence),
    .io_scalarMemory_rsp_ready_flat(smem_rsp_ready),
    .io_scalarMemory_rsp_valid_flat(smem_rsp_valid),
    // response owner slot: the real completion tag the LSU demux produced,
    // returned to the Core verbatim. Tying it to zero would corrupt the
    // identity of every completion reaching the backend.
    .io_scalarMemory_rsp_bits_owner_ctx_slot_flat(smem_rsp_owner_slot),
    .io_scalarMemory_rsp_bits_owner_ctx_generation_flat(smem_rsp_owner_gen),
    .io_scalarMemory_rsp_bits_owner_owner_op_seq_flat(smem_rsp_owner_seq),
    .io_scalarMemory_rsp_bits_owner_subop_id_flat(smem_rsp_owner_subop),
    .io_scalarMemory_rsp_bits_pc_flat(smem_rsp_pc),
    .io_scalarMemory_rsp_bits_data_flat(smem_rsp_data),
    .io_scalarMemory_rsp_bits_rd_flat(smem_rsp_rd),
    .io_scalarMemory_rsp_bits_write_flat(smem_rsp_write),
    .io_scalarMemory_rsp_bits_float_reg_flat(smem_rsp_flt),
    .io_scalarMemory_rsp_bits_final_state_flat(smem_rsp_final),
    .io_scalarMemory_rsp_bits_error_flat(smem_rsp_err),
    // C041 scalar-only proof source: the architectural merged storeComplete is
    // restored in the Core for vector-store retirement; this proof tap is the
    // C031 scalar store acceptance it actually joins against.
    .io_scalarStoreComplete_valid(core_sc_src_valid),
    .io_scalarStoreComplete_bits_ctx_slot(core_sc_src_ctx_slot),
    .io_scalarStoreComplete_bits_ctx_generation(core_sc_src_ctx_generation),
    .io_scalarStoreComplete_bits_owner_op_seq(core_sc_src_owner_op_seq),
    .io_sc_sink_valid(core_sc_sink_valid),
    .io_sc_sink_ctx_slot(core_sc_sink_ctx_slot),
    .io_sc_sink_ctx_generation(core_sc_sink_ctx_generation),
    .io_sc_sink_owner_op_seq(core_sc_sink_owner_op_seq),
    .io_retireOwner_valid_flat(rt_owner_valid),
    .io_retireOwner_bits_ctx_slot_flat(),
    .io_retireOwner_bits_ctx_generation_flat(rt_owner_gen),
    .io_retireOwner_bits_owner_op_seq_flat(rt_owner_seq),
    .io_retireOwner_bits_subop_id_flat(rt_owner_subop),
    .io_retireDebug_inst_0_valid_flat(dbgi0_valid),
    .io_retireDebug_inst_0_bits_pc_flat(dbgi0_pc),
    .io_retireDebug_inst_0_bits_inst_flat(dbgi0_inst),
    .io_retireDebug_inst_0_bits_idx_flat(dbgi0_idx),
    .io_retireDebug_inst_0_bits_data_flat(dbgi0_data),
    .io_retireDebug_inst_0_bits_trap_flat(dbgi0_trap),
    .io_retireDebug_inst_1_valid_flat(dbgi1_valid),
    .io_retireDebug_inst_1_bits_pc_flat(dbgi1_pc),
    .io_retireDebug_inst_1_bits_inst_flat(dbgi1_inst),
    .io_retireDebug_inst_1_bits_idx_flat(dbgi1_idx),
    .io_retireDebug_inst_1_bits_data_flat(dbgi1_data),
    .io_retireDebug_inst_1_bits_trap_flat(dbgi1_trap),
    .io_retireDebug_inst_2_valid_flat(dbgi2_valid),
    .io_retireDebug_inst_2_bits_pc_flat(dbgi2_pc),
    .io_retireDebug_inst_2_bits_inst_flat(dbgi2_inst),
    .io_retireDebug_inst_2_bits_idx_flat(dbgi2_idx),
    .io_retireDebug_inst_2_bits_data_flat(dbgi2_data),
    .io_retireDebug_inst_2_bits_trap_flat(dbgi2_trap),
    .io_retireDebug_inst_3_valid_flat(dbgi3_valid),
    .io_retireDebug_inst_3_bits_pc_flat(dbgi3_pc),
    .io_retireDebug_inst_3_bits_inst_flat(dbgi3_inst),
    .io_retireDebug_inst_3_bits_idx_flat(dbgi3_idx),
    .io_retireDebug_inst_3_bits_data_flat(dbgi3_data),
    .io_retireDebug_inst_3_bits_trap_flat(dbgi3_trap),
    .io_retireDebug_inst_4_valid_flat(dbgi4_valid),
    .io_retireDebug_inst_4_bits_pc_flat(dbgi4_pc),
    .io_retireDebug_inst_4_bits_inst_flat(dbgi4_inst),
    .io_retireDebug_inst_4_bits_idx_flat(dbgi4_idx),
    .io_retireDebug_inst_4_bits_data_flat(dbgi4_data),
    .io_retireDebug_inst_4_bits_trap_flat(dbgi4_trap),
    .io_retireDebug_inst_5_valid_flat(dbgi5_valid),
    .io_retireDebug_inst_5_bits_pc_flat(dbgi5_pc),
    .io_retireDebug_inst_5_bits_inst_flat(dbgi5_inst),
    .io_retireDebug_inst_5_bits_idx_flat(dbgi5_idx),
    .io_retireDebug_inst_5_bits_data_flat(dbgi5_data),
    .io_retireDebug_inst_5_bits_trap_flat(dbgi5_trap),
    .io_retireDebug_inst_6_valid_flat(dbgi6_valid),
    .io_retireDebug_inst_6_bits_pc_flat(dbgi6_pc),
    .io_retireDebug_inst_6_bits_inst_flat(dbgi6_inst),
    .io_retireDebug_inst_6_bits_idx_flat(dbgi6_idx),
    .io_retireDebug_inst_6_bits_data_flat(dbgi6_data),
    .io_retireDebug_inst_6_bits_trap_flat(dbgi6_trap),
    .io_retireDebug_inst_7_valid_flat(dbgi7_valid),
    .io_retireDebug_inst_7_bits_pc_flat(dbgi7_pc),
    .io_retireDebug_inst_7_bits_inst_flat(dbgi7_inst),
    .io_retireDebug_inst_7_bits_idx_flat(dbgi7_idx),
    .io_retireDebug_inst_7_bits_data_flat(dbgi7_data),
    .io_retireDebug_inst_7_bits_trap_flat(dbgi7_trap),
    .io_retireDelta_valid_flat(rt_delta_valid),
    .io_retireDelta_owner_ctx_slot_flat(),
    .io_retireDelta_owner_ctx_generation_flat(),
    .io_retireDelta_owner_owner_op_seq_flat(),
    .io_retireDelta_owner_subop_id_flat(),
    .io_retireDelta_fflags_flat(rt_delta_fflags),
    .io_retireDelta_vxsat_flat(rt_delta_vxsat),
    .io_retireDelta_replaceFflags_flat(rt_delta_rff),
    .io_retireDelta_replaceVxsat_flat(rt_delta_rvx),
    .io_retireDelta_commitsFrm_flat(),
    .io_retireDelta_frmValue_flat()
`ifdef CN_VME_NATIVE
    ,.io_ctx_vmeE1ReqValid_flat(vme_e1_req)
    ,.io_ctx_vmeE1HeadOpSeq_flat(vme_e1_head_seq)
`ifdef CN_CU_EXEC_N1
    ,.cu_early_live_flat(cu_early_live),.cu_early_known_flat(cu_early_known)
    ,.cu_early_start_flat(cu_early_start),.cu_early_len_flat(cu_early_len)
`endif
    ,.io_ctx_vmeE1Allow_flat(vme_e1_allow)
    ,.io_ctx_vmeE1RegionParked_flat(vme_e1_parked)
    ,.io_ctx_vmeE1Redirect_flat(vme_e1_redirect)
    ,.io_ctx_e1ModeSnapshotVl_flat(e1_snap_vl)
    ,.io_ctx_e1ModeSnapshotVtype_flat(e1_snap_vtype)
    ,.io_ctx_e1ModeSnapshotMtype_flat(e1_snap_mtype)
    ,.io_ctx_vmeE2AcceptValid_flat(vme_e2_valid)
    ,.io_ctx_vmeE2AcceptCtx_flat(vme_e2_ctx)
    ,.io_ctx_vmeE2AcceptIsTile_flat(vme_e2_is_tile)
    ,.io_ctx_vmeE2AcceptRobTag_flat(vme_e2_tag_flat)
    ,.io_ctx_vmeE2AcceptOpClass_flat(vme_e2_op_class)
    ,.io_ctx_vmeSettleValid_flat(vs_valid)
    ,.io_ctx_vmeSettleFire_flat(vs_fire)
    ,.io_ctx_vmeSettleClampViol_flat(vs_clamp)
    ,.io_ctx_vmeSettleMsetIsTn_flat(vs_is_tn)
    ,.io_ctx_vmeSettlePrevVlNz_flat(vs_prev_vl_nz)
    ,.io_ctx_vmeSettleOpClass_flat(vs_op_class)
    ,.io_ctx_vmeSettleSeedKind_flat(vs_seed_kind)
    ,.io_ctx_vmeSettleFrm_flat(vs_frm)
    ,.io_ctx_vmeSettleTileIdx_flat(vs_tile_idx)
    ,.io_ctx_vmeSettleStateVtype_flat(vs_vtype)
    ,.io_ctx_vmeSettleStateMtype_flat(vs_mtype)
    ,.io_ctx_vmeSettlePc_flat(vs_pc)
    ,.io_ctx_vmeSettleCtx_flat(vs_ctx)
    ,.io_ctx_vmeSettleCtxGen_flat(vs_ctx_gen)
`ifdef CN_CU_R5_EXEC
    ,.io_ctx_vmeSettleStateVl_flat(cu_r5_vl)
`else
    ,.io_ctx_vmeSettleStateVl_flat()
`endif
    ,.io_ctx_vmeSettleRobTag_flat(vs_robtag)
    ,.io_ctx_modePolicyReject_flat(vme_mode_reject)
    ,.io_ctx_cnFlagsValid_flat(rvv_fl_valid)
    ,.io_ctx_cnFlagsTag_flat(rvv_fl_tag_flat)
    ,.io_ctx_cnFlagsFflags_flat(rvv_fl_fflags)
    ,.io_ctx_cnFlagsVxsat_flat(rvv_fl_vxsat)
    ,.io_ctx_cnFlagsOwnerCtx_flat(rvv_fl_owner)
    ,.io_ctx_cnZvtFlagsValid_flat(zvt_fl_valid)
    ,.io_ctx_cnZvtFlagsTag_flat(zvt_fl_tag_flat)
    ,.io_ctx_cnZvtFlagsFflags_flat(zvt_fl_fflags)
    ,.io_ctx_cnZvtFlagsOwnerCtx_flat(zvt_fl_owner)
    ,.io_ctx_cnCtxFflags_flat(cn_ctx_fflags)
    ,.io_ctx_cnCtxZvtFflags_flat(cn_ctx_zvt_fflags)
    ,.io_ctx_cnCtxVxsat_flat(cn_ctx_vxsat)
    ,.io_ctx_zvtComputeDone(zvt_compute_done)
    ,.io_ctx_zvtStateCommitted(zvt_state_committed)
    ,.io_ctx_vmeRtValid(zvt_vme_rt_valid)
    ,.io_ctx_vmeRtRobTag(zvt_vme_rt_tag)
    ,.io_ctx_zvtBusy(zvt_busy)
    ,.io_ctx_zvtModeFault(zvt_mode_fault)
    ,.io_ctx_zvtModeFaultOwner(zvt_mode_fault_owner)
    ,.io_ctx_zvtModeFaultTag(zvt_mode_fault_tag)
    ,.io_ctx_vmeLsuOwnerErr(vme_lsu_owner_err)
    ,.io_ctx_declValid_flat(decl_valid)
    ,.io_ctx_declKind_flat(decl_kind)
    ,.io_ctx_declChainId_flat(decl_chain)
    ,.io_ctx_declPc_flat(decl_pc)
    ,.io_ctx_cnFlagsOwner_0_ctx_slot()
    ,.io_ctx_cnFlagsOwner_0_ctx_generation()
    ,.io_ctx_cnFlagsOwner_0_owner_op_seq()
    ,.io_ctx_cnFlagsOwner_0_subop_id()
    ,.io_ctx_cnFlagsOwner_1_ctx_slot()
    ,.io_ctx_cnFlagsOwner_1_ctx_generation()
    ,.io_ctx_cnFlagsOwner_1_owner_op_seq()
    ,.io_ctx_cnFlagsOwner_1_subop_id()
    ,.io_ctx_cnFlagsOwner_2_ctx_slot()
    ,.io_ctx_cnFlagsOwner_2_ctx_generation()
    ,.io_ctx_cnFlagsOwner_2_owner_op_seq()
    ,.io_ctx_cnFlagsOwner_2_subop_id()
    ,.io_ctx_cnFlagsOwner_3_ctx_slot()
    ,.io_ctx_cnFlagsOwner_3_ctx_generation()
    ,.io_ctx_cnFlagsOwner_3_owner_op_seq()
    ,.io_ctx_cnFlagsOwner_3_subop_id()
    ,.io_ctx_cnZvtFlagsOwner_0_ctx_slot()
    ,.io_ctx_cnZvtFlagsOwner_0_ctx_generation()
    ,.io_ctx_cnZvtFlagsOwner_0_owner_op_seq()
    ,.io_ctx_cnZvtFlagsOwner_0_subop_id()
    ,.io_ctx_cnZvtFlagsOwner_1_ctx_slot()
    ,.io_ctx_cnZvtFlagsOwner_1_ctx_generation()
    ,.io_ctx_cnZvtFlagsOwner_1_owner_op_seq()
    ,.io_ctx_cnZvtFlagsOwner_1_subop_id()
    ,.io_ctx_cnZvtFlagsOwner_2_ctx_slot()
    ,.io_ctx_cnZvtFlagsOwner_2_ctx_generation()
    ,.io_ctx_cnZvtFlagsOwner_2_owner_op_seq()
    ,.io_ctx_cnZvtFlagsOwner_2_subop_id()
    ,.io_ctx_cnZvtFlagsOwner_3_ctx_slot()
    ,.io_ctx_cnZvtFlagsOwner_3_ctx_generation()
    ,.io_ctx_cnZvtFlagsOwner_3_owner_op_seq()
    ,.io_ctx_cnZvtFlagsOwner_3_subop_id()
    ,.io_ctx_declOwnerCtx_flat()
    ,.io_ctx_declOwnerGen_flat()
    ,.io_ctx_declOwnerOpSeq_flat()
    ,.io_ctx_declOwnerSubop_flat()
    ,.io_dm_csr_bits_imm('0)
    ,.io_dbus_valid(vdbus_valid)
    ,.io_dbus_ready(vdbus_ready)
    ,.io_dbus_write(vdbus_write)
    ,.io_dbus_pc(vdbus_pc)
    ,.io_dbus_addr(vdbus_addr)
    ,.io_dbus_size(vdbus_size)
    ,.io_dbus_wdata(vdbus_wdata)
    ,.io_dbus_wmask(vdbus_wmask)
    ,.io_dbus_rdata(vdbus_rdata)
    ,.io_dbusOwner_ctx_slot(dbus_owner_slot)
    ,.io_dbusOwner_ctx_generation(dbus_owner_gen)
    ,.io_dbusOwner_owner_op_seq(dbus_owner_seq)
    ,.io_dbusOwner_subop_id(dbus_owner_subop)
`endif
  );

`ifdef VERILATOR
  // ==================================================================
  // C041 T-11 test-only issue-resource gate (verification only).
  //
  // Sits at the actual ingress of the C038 scalar_helper_issue adapter,
  // between the Core's presentation (nx_issue_valid, the producer) and the
  // adapter (hx_adp_valid, the consumer). While closed it masks BOTH sides
  // of the one handshake — the valid the adapter sees (every owner request
  // and `consumed` are qualified by instr_valid_i, so no side effect, no
  // duplicate) and the ready the Core sees (the lane pops only on
  // valid && ready && accepting(rsp), and a ready beside a non-accepting
  // rsp would be consumed-with-fault) — and the Core's scheduling hint
  // (nx_owner_ready) follows the same bit, so a denied Context is held off
  // its peer (helperHold) on denied edges and re-offers the very same
  // carrier only on passing edges. The first presentation of a carrier is
  // never suppressed: the Core presents it before any stall record exists.
  //
  //   jitter — the seeded LFSR bit, bounded to T11_MAX_DENY-1 consecutive
  //            denied edges, for every helper operation of every Context.
  //   hold   — a directed window of t11_issue_ready_jitter_cycles_i edges
  //            on Context 0's first event.wait carrier: its handshake stays
  //            closed for the whole window while the hint keeps following the
  //            seed bit, so Context 0 re-offers the same carrier on passing
  //            edges and is denied each time and no peer is ever held.
  // Zero length is the combinational passthrough of the production Tile.
  // ==================================================================
  localparam int unsigned T11_MAX_DENY = 8;
  localparam logic [15:0] T11_LFSR_NONZERO = 16'hace1;
  // The event.wait bit of the per-kind hint (NexusHelperKind order:
  // mfe.submit, event.wait, phase.signal, task.ret). In the production Tile it
  // is the event table's valid-gated wait_ready|wait_reject, i.e. it is high
  // only while a WAIT is being presented — a presented legal WAIT is always
  // consumed or rejected in its presentation cycle. Once this gate has denied
  // a WAIT, that bit could never rise again and the Core would hold the
  // Context off forever, so with the gate enabled the bit the Core receives is
  // the presentation-independent retry permit (the same fact) gated by the
  // seed bit. The real verdict still comes only from the handshake (rsp).
  localparam logic [3:0] T11_WAIT_HINT_BIT = 4'b0010;
  logic        t11_enabled, t11_raw, t11_pass, t11_open;
  logic        t11_offer0, t11_hold_window, t11_hold_applies;
  logic        t11_hold_active, t11_hold_done, t11_trig;
  logic [15:0] t11_seed_state, t11_state, t11_lfsr, t11_lfsr_next;
  logic [3:0]  t11_deny_run;
  logic [31:0] t11_hold_left, t11_submit_fires;
  logic [1:0]  t11_kind;
  logic        t11_kind_legal, t11_core_accepted;

  assign t11_enabled = t11_issue_ready_jitter_cycles_i != 32'd0;
  // the Core's own verdict on the presented carrier (its dispatch boundary)
  assign t11_core_accepted = u_core.u_core.score.dispatch.io_nexusHelper_accepted;
  // helper kind of the presented instruction: the adapter's own CSR table
  // (c038_scalar_pkg / cn_offsets.svh), never a handwritten address
  always_comb begin
    t11_kind       = 2'd0;
    t11_kind_legal = 1'b0;
    case (nx_instr[31:20])
      12'(CN_CSR_NEXUS_MFE_SUBMIT):   begin t11_kind = 2'd0; t11_kind_legal = 1'b1; end
      12'(CN_CSR_NEXUS_EVENT_WAIT):   begin t11_kind = 2'd1; t11_kind_legal = 1'b1; end
      12'(CN_CSR_NEXUS_PHASE_SIGNAL): begin t11_kind = 2'd2; t11_kind_legal = 1'b1; end
      12'(CN_CSR_NEXUS_TASK_RET):     begin t11_kind = 2'd3; t11_kind_legal = 1'b1; end
      default: ;
    endcase
  end
  // Context 0's presentation, and the directed hold on its first WAIT carrier
  assign t11_offer0 = nx_issue_valid && !nx_owner_ctx_slot;
  assign t11_trig   = rst_n && t11_enabled && !t11_hold_done && !t11_hold_active &&
                      t11_offer0 && t11_kind_legal && (t11_kind == 2'd1);
  assign t11_hold_window  = t11_hold_active || t11_trig;
  assign t11_hold_applies = t11_hold_window && t11_offer0;
  assign t11_open         = t11_pass && !t11_hold_applies;
  always_comb begin
    t11_seed_state = t11_issue_ready_jitter_seed_i[15:0] ^ t11_issue_ready_jitter_seed_i[31:16];
    if (t11_seed_state == 16'd0) t11_seed_state = T11_LFSR_NONZERO;
    t11_state = (t11_lfsr == 16'd0) ? t11_seed_state : t11_lfsr;
  end
  // x^16 + x^14 + x^13 + x^11 + 1 (maximal length). The register is 0 only
  // before its first enabled edge; the operating state is the seed state from
  // the first enabled tick on and, being nonzero, never returns to 0.
  assign t11_lfsr_next = {t11_state[14:0],
                          t11_state[15] ^ t11_state[13] ^ t11_state[12] ^ t11_state[10]};
  assign t11_raw  = t11_state[0];
  assign t11_pass = !t11_enabled || t11_raw || (t11_deny_run == 4'(T11_MAX_DENY - 1));
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      t11_lfsr         <= 16'd0;
      t11_deny_run     <= '0;
      t11_hold_active  <= 1'b0;
      t11_hold_done    <= 1'b0;
      t11_hold_left    <= 32'd0;
      t11_submit_fires <= 32'd0;
    end else if (t11_enabled) begin
      t11_lfsr <= t11_lfsr_next;
      // a denied run is cut at T11_MAX_DENY-1 edges by t11_pass itself
      if (t11_pass) t11_deny_run <= '0;
      else          t11_deny_run <= t11_deny_run + 4'd1;
      if (t11_trig) begin
        // the window is this edge plus hold_left+1 more (the probe already
        // reports cycles-1 on this edge); a one-edge window ends here.
        if (t11_issue_ready_jitter_cycles_i == 32'd1) begin
          t11_hold_done <= 1'b1;
        end else begin
          t11_hold_active <= 1'b1;
          t11_hold_left   <= t11_issue_ready_jitter_cycles_i - 32'd2;
        end
      end else if (t11_hold_active) begin
        if (t11_hold_left == 32'd0) begin
          t11_hold_active <= 1'b0;
          t11_hold_done   <= 1'b1;
        end else begin
          t11_hold_left <= t11_hold_left - 32'd1;
        end
      end
      if (t11_core_accepted && t11_offer0 && t11_kind_legal && (t11_kind == 2'd0)) begin
        t11_submit_fires <= t11_submit_fires + 32'd1;
      end
    end
  end
  // the gate itself: one bit on both sides of the handshake and on the hint
  assign hx_adp_valid   = t11_open ? nx_issue_valid : 1'b0;
  assign nx_issue_ready = t11_open ? hx_adp_ready   : 1'b0;
  assign nx_owner_ready = (nx_owner_ready_phys | (t11_enabled ? T11_WAIT_HINT_BIT : 4'b0000)) &
                         {4{t11_pass}};
`endif

  // ==================================================================
  // endpoint
  // ==================================================================
  logic [1:0] ep_fwd_valid, ep_fwd_ready;
  logic [9:0] ep_fwd_words;
  logic [2175:0] ep_fwd_frame;
  logic        ep_stop_ready, ep_stop_reject;
  logic [CONTEXT_COUNT-1:0] ep_phase_req_ready;
  logic [CONTEXT_COUNT-1:0] ep_ctx_accepted, ep_ctx_cancelled, ep_ctx_executable, ep_ctx_final;
  c033_event_pkg::owner_t [CONTEXT_COUNT-1:0] ep_ctx_owner;
  // physical retirement fact of the control endpoint (C041): one pulse per
  // matched, already-drained local RETIRE, with that Task's exact generations
  logic        ep_ctx_retired;
  logic [63:0] ep_retired_slot, ep_retired_generation, ep_retired_arena;
  logic [CONTEXT_COUNT-1:0] ep_launch_closed, ep_place_valid;
  logic [CONTEXT_COUNT*64-1:0] ep_launch_count;
  logic [CONTEXT_COUNT*EP_DESC_SLOTS*EP_DESC_W-1:0] ep_launch_desc_flat;
  logic [CONTEXT_COUNT*BIND_ID_W*64-1:0] ep_launch_program_flat;
  logic [CONTEXT_COUNT*64-1:0] ep_place_ctx_gen, ep_place_arena_gen, ep_place_reserved, ep_place_stripe;
  logic [CONTEXT_COUNT*BANKS*BYTE_AW-1:0] ep_place_bank_base, ep_place_bank_bytes;
  logic [CONTEXT_COUNT-1:0] ep_inv_valid, ep_inv_ready, ep_inv_ack, ep_inv_rej;
  logic [CONTEXT_COUNT-1:0][BANK_IDX_W-1:0] ep_inv_bank;
  logic [CONTEXT_COUNT-1:0][BANK_ADDR_W-1:0] ep_inv_addr;
  logic [CONTEXT_COUNT-1:0][BANK_LEN_W-1:0] ep_inv_len;
  logic [CONTEXT_COUNT*64-1:0] ep_inv_alloc, ep_inv_gen;
  logic [1:0] ep_t2g_valid, ep_t2g_ready;
  logic [9:0] ep_t2g_words;
  logic [2175:0] ep_t2g_frame;
  logic ep_proto_err, ep_owner_err, ep_silent_drop;
  logic [CONTEXT_COUNT-1:0] lsu_outstanding32 [CONTEXT_COUNT];
  logic ep_reset_active, ep_reset_done;

  // w4 closure / region projections (scalar tile: no region engine)
  logic [CONTEXT_COUNT-1:0] w4_closed, region_ended, no_old_inflight;

  // ---- C017 drain evidence, derived from live subsystem state ----
  logic [4:0] tile_drain_evidence;
  logic       any_lsu_outstanding, any_mshr_wait;
  logic       refs_zero;
  logic [31:0] exec_refs_live;
  always_comb begin
    any_lsu_outstanding = 1'b0;
    any_mshr_wait       = 1'b0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      if (lsu_outstanding[c] != 32'd0) any_lsu_outstanding = 1'b1;
      if (cp_wait_mshr[c] != 64'd0)    any_mshr_wait       = 1'b1;
    end
  end
  // Execution references: the install_service counts per {prog, epoch} for
  // its own invalidate drain; the endpoint's refs_zero asks the TILE-level
  // fact. launch_ctl emits exactly one inc/dec pair per actual task lifetime
  // against verified identities, so a tile-wide live counter is exact.
  // inc/dec never collide for the same counter operation (inc dominates on a
  // simultaneous pair, which cannot target a zero live count).
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      exec_refs_live <= 32'd0;
    end else begin
      case ({is_exec_inc, is_exec_dec})
        2'b10:   exec_refs_live <= exec_refs_live + 32'd1;
        2'b01:   exec_refs_live <= (exec_refs_live == 32'd0) ? 32'd0 : exec_refs_live - 32'd1;
        default: exec_refs_live <= exec_refs_live;
      endcase
    end
  end
  // INVALIDATE waits for program references and the table's abandon_ready
  // (no pending event or consumer pin). Its fire releases unreachable future
  // uses. Requiring an empty table *before* that fire deadlocks after MARK.
  assign refs_zero = (exec_refs_live == 32'd0);
  assign tile_drain_evidence[0] = !any_lsu_outstanding;
  assign tile_drain_evidence[1] = !(mfe_mem_req_valid && mfe_mem_req_ready) &&
                                  !(cp_mem_req_valid && cp_mem_req_ready) &&
                                  !mb_t2g_valid;
  assign tile_drain_evidence[2] = !any_mshr_wait;
`ifdef CN_CU_EXEC_N1
  // C034 DRAIN precedes MARK. A CU transfer/grant with a producer still
  // owing W6 its result is not quiescent: MARK would consume the key first.
  // This is NOT a wait for all PENDING events or unused future references.
  assign tile_drain_evidence[3] = (mfe_outstanding == '0) &&
                                  (!cu_exec_session_i || !(|cu_outstanding));
`else
  assign tile_drain_evidence[3] = (mfe_outstanding == '0);
`endif
  assign tile_drain_evidence[4] = 1'b1;  // no debug transport exists in this tile

  tile_ctrl_endpoint #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .TILE_ID(TILE_ID), .TICKET_ENTRIES(TICKET_ENTRIES), .DESC_SLOTS(EP_DESC_SLOTS)
  ) u_endpoint (
    .clk, .rst_n,
    .g2t_valid_i(g2t_valid[1:0]), .g2t_ready_o(g2t_ready[1:0]),
    .g2t_words_flat_i(g2t_words_flat[9:0]), .g2t_frame_flat_i(g2t_frame_flat[2175:0]),
    .t2g_valid_o(ep_t2g_valid), .t2g_ready_i(ep_t2g_ready),
    .t2g_words_flat_o(ep_t2g_words), .t2g_frame_flat_o(ep_t2g_frame),
    .fwd_valid_o(ep_fwd_valid), .fwd_ready_i(ep_fwd_ready),
    .fwd_words_flat_o(ep_fwd_words), .fwd_frame_flat_o(ep_fwd_frame),
    .task_ret_valid_i(hx_ret_valid), .task_ret_owner_i(hx_ret_owner),
    .task_ret_ready_o(ep_stop_ready), .task_ret_reject_o(ep_stop_reject),
    .backend_drained_i(core_backend_drained),
    .backend_drained_generation_i(core_drained_generation),
`ifdef CN_VME_NATIVE
    .launch_pending_i(ep_launch_pending),
`else
    .launch_pending_i(core_pending_launch),
`endif
    .w6_idle_i(~core_wait_busy), .w4_old_inflight_i(~no_old_inflight),
    // polarity: the endpoint port counts outstanding old-epoch memory work
    // (1 = drain blocked); the tile-local projection `no_old_inflight` is the
    // positive closure form (1 = nothing outstanding). Passing it uninverted
    // made drain_ready permanently false whenever the LSU was idle — the
    // terminal chain deadlocked after every completed kernel.
    .region_ended_i(region_ended), .w4_closed_i(w4_closed),
    .phase_req_valid_i(hx_phase_valid_perctx), .phase_req_ready_o(ep_phase_req_ready),
    .phase_req_owner_i(hx_phase_owner_perctx), .phase_req_direction_i(hx_phase_dir_perctx),
    .phase_probe_o(ep_phase_probe),
    .program_ready_i(core_program_ready), .fetch_gate_open_i(core_program_ready),
    .profile_generation_i(64'd1),
    .group_poisoned_i(fc_poisoned), .reset_fault_ref_i(64'd0),
    .clear_ingress_valid_o(), .clear_ingress_ready_i(1'b1),
    // C017 drain evidence bits 0..4, each derived from live memory/debug
    // subsystem state (never tied): bit0 accepted-zero = no LSU-tracked
    // accepted work outstanding anywhere; bit1 queue-empty = no MFE or
    // cache-path memory request presented to the bridge in flight;
    // bit2 mshr-empty = no miss-path waiter count nonzero in any context;
    // bit3 transfer-quiescent = MFE and any CU action publishers drained;
    // bit4 no-pending-debug = the tile exposes no debug transport, so the
    // held-low DM inputs are the exact evidence.
    .drain_evidence_i(tile_drain_evidence), .post_event_clear_i(!mb_t2g_valid),
    .mark_events_o(ep_mark_events), .mark_count_i(ev_mark_count),
`ifdef CN_CU_V4_EXEC
    .invalidate_valid_o(ep_invalidate_valid),
    .invalidate_ready_i(cu_exec_session_i ? (is_reset_inv_ready && pb_reset_inv_ready) : 1'b1),
`else
    .invalidate_valid_o(), .invalidate_ready_i(1'b1),
`endif
    .refs_zero_i(refs_zero), .abandon_ready_i(ev_abandon_ready), .abandon_events_o(ep_abandon_events),
    .rebuild_valid_o(), .rebuild_ready_i(ev_live_events == '0),
    .issue_frozen_o(), .reset_active_o(ep_reset_active), .reset_done_o(ep_reset_done), .reset_failure_o(), .reset_ref_o(),
`ifdef CN_CU_V4_EXEC
    .is_quiescent_snapshot_o(), .stale_cancels_o(cu_v4_stale_cancels_o),
    .cancel_fault_o(ep_cancel_fault), .reset_req_reject_o(ep_reset_req_reject),
`else
    .is_quiescent_snapshot_o(), .stale_cancels_o(), .cancel_fault_o(), .reset_req_reject_o(),
`endif
    // External-fault abort: the latched first fault is the owner. Severity 2
    // (tile-scoped) faults abort with TS_ERROR regardless of attribution;
    // severity 1 aborts the attributed task. The reference is the live
    // first-fault sequence (suppressed counter + capture presence).
`ifdef CN_CU_EXEC_N1
    .fault_abort_valid_i(flt_rec_valid && (!cu_exec_session_i || !cu_abort_sent)),
    .fault_abort_ready_o(cu_abort_ready),
`else
    .fault_abort_valid_i(flt_rec_valid), .fault_abort_ready_o(),
`endif
    .fault_abort_owner_i(flt_rec.owner),
    .fault_abort_status_i(TS_ERROR),
    .fault_abort_ref_i(flt_rec.code),
    .inv_valid_o(ep_inv_valid), .inv_ready_i(ep_inv_ready),
    .inv_bank_o(ep_inv_bank), .inv_addr_o(ep_inv_addr), .inv_len_o(ep_inv_len),
    .inv_ack_i(ep_inv_ack), .inv_rej_i(ep_inv_rej), .inv_rej_code_i('0),
    .inv_alloc_o(ep_inv_alloc), .inv_gen_o(ep_inv_gen),
    .place_valid_o(ep_place_valid),
    .place_ctx_generation_o(ep_place_ctx_gen), .place_arena_generation_o(ep_place_arena_gen),
    .place_bank_base_o(ep_place_bank_base), .place_bank_bytes_o(ep_place_bank_bytes),
    .place_reserved_bytes_o(ep_place_reserved), .place_stripe_bytes_o(ep_place_stripe),
    .ctx_ledger_state_o(), .ctx_frame_state_o(),
    .launch_closed_o(ep_launch_closed), .launch_desc_flat_o(ep_launch_desc_flat),
    .launch_count_o(ep_launch_count), .launch_program_flat_o(ep_launch_program_flat),
    .ctx_final_committed_o(ep_ctx_final), .ctx_accepted_o(ep_ctx_accepted),
    .ctx_executable_o(ep_ctx_executable), .ctx_cancelled_o(ep_ctx_cancelled),
`ifdef CN_CU_EXEC_N1
    .cu_exec_session_i,.cu_final_valid_o,.cu_final_key_o,
    .cu_finish_ok_i(cu_finish_ok),.cu_old_terminal_o(cu_old_terminal),
`endif
`ifdef CN_CU_V4_EXEC
    .cu_v4_lu_fire_i(cu_v4_lu_fire),
    .cu_v4_lu_phase_gen_i(cu_v4_lu_phase_gen),
    .cu_v4_lu_pairs_i(cu_v4_lu_pairs),
    .cu_v4_lu_valid_o(cu_v4_lu_valid_o),
    .cu_v4_lu_ready_i(cu_v4_lu_ready_i),
    .cu_v4_lu_schema_ver_o(cu_v4_lu_schema_ver_o),
    .cu_v4_lu_launch_gen_o(cu_v4_lu_launch_gen_o),
    .cu_v4_lu_root_launch_gen_o(cu_v4_lu_root_launch_gen_o),
    .cu_v4_lu_dispatch_ord_o(cu_v4_lu_dispatch_ord_o),
    .cu_v4_lu_task_id_o(cu_v4_lu_task_id_o),
    .cu_v4_lu_ctx_handle_o(cu_v4_lu_ctx_handle_o),
    .cu_v4_lu_tile_id_o(cu_v4_lu_tile_id_o),
    .cu_v4_lu_ctx_slot_o(cu_v4_lu_ctx_slot_o),
    .cu_v4_lu_ctx_gen_o(cu_v4_lu_ctx_gen_o),
    .cu_v4_lu_prog_epoch_o(cu_v4_lu_prog_epoch_o),
    .cu_v4_lu_frame_gen_o(cu_v4_lu_frame_gen_o),
    .cu_v4_lu_phase_gen_o(cu_v4_lu_phase_gen_o),
    .cu_v4_lu_ticket_key_o(cu_v4_lu_ticket_key_o),
    .cu_v4_lu_release_seq_o(cu_v4_lu_release_seq_o),
    .cu_v4_lu_granted_pairs_o(cu_v4_lu_granted_pairs_o),
    .cu_v4_lu_released_pairs_o(cu_v4_lu_released_pairs_o),
    .cu_v4_lu_released_terms_o(cu_v4_lu_released_terms_o),
    .reset_resume_fire_o(ep_reset_resume_fire),
    .cu_v4_stale_retires_o(cu_v4_stale_retires_o),
`endif
    .ctx_owner_o(ep_ctx_owner),
    .ctx_retired_o(ep_ctx_retired),
    .ctx_retired_slot_o(ep_retired_slot),
    .ctx_retired_generation_o(ep_retired_generation),
    .ctx_retired_arena_o(ep_retired_arena),
    .ticket_live_o(), .pool_version_o(), .proto_error_o(ep_proto_err),
    .proto_error_tix_o(), .silent_drop_o(ep_silent_drop), .owner_error_o(ep_owner_err),
    .ledger_busy_o(), .report_fire_o(), .report_kind_o(), .report_version_o(),
    .report_arena_o(), .t2g_ctrl_kind_o(), .t2g_evt_kind_o(), .t2g_evt_rpt_o()
  );

  // ==================================================================
  // CTRL/EVENT forward consumer + CAPS_RESP mux
  // ==================================================================
  logic         fc_resp_valid, fc_resp_ready;
  logic [4:0]   fc_resp_words;
  logic [1087:0] fc_resp_frame;
  logic         fc_poisoned, fc_gate_open, fc_fault_ack;
  logic [63:0]  fc_fault_ack_tile;
  c033_event_pkg::completion_t  fc_notify_comp;
  logic         fc_notify_valid, fc_notify_ready;

  ctrl_fwd_consumer #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .PROG_SLOTS(PROG_SLOTS), .TILE_ID(TILE_ID)
  ) u_fwd (
    .clk, .rst_n,
`ifdef CN_CU_V4_EXEC
    .reset_resume_fire_i(ep_reset_resume_fire),
`endif
    .fwd_valid_i(ep_fwd_valid), .fwd_ready_o(ep_fwd_ready),
    .fwd_words_flat_i(ep_fwd_words), .fwd_frame_flat_i(ep_fwd_frame),
    .resp_valid_o(fc_resp_valid), .resp_ready_i(fc_resp_ready),
    .resp_words_o(fc_resp_words), .resp_frame_o(fc_resp_frame),
    .group_poisoned_o(fc_poisoned), .gate_open_o(fc_gate_open),
    .fault_ack_valid_o(fc_fault_ack), .fault_ack_tile_o(fc_fault_ack_tile),
    .notify_comp_o(fc_notify_comp), .notify_valid_o(fc_notify_valid),
    .notify_ready_i(fc_notify_ready),
    .query_count_o(), .gate_count_o(), .poison_count_o(), .faultack_count_o(),
    .notify_count_o(), .dropped_unsupported_o(), .unsupported_seen_o()
  );

  // CTRL T2G mux: endpoint frames win; the caps response waits.
  // ==================================================================
  // first fault latch + FAULT_REPORT emission (C034 W6-03, C015 record)
  // ==================================================================
  // Fault sources are real architectural/engine fault facts only: the
  // memory bridge (memory transport faults), the scalar helper issue
  // adapter (C038 protocol faults), the install service (residency /
  // verification faults) and the Core's own architectural freeze
  // (io.ctx.tileIssueFreeze is the core OUTPUT of its internal fail-stop
  // latch: set when an instruction fault retires or a bank fault raises;
  // recovery is Group reset). Invariant errors stay on the C ABI fatal
  // path. Ctx attribution uses the presenting owner where one exists; the
  // core freeze attributes the currently-issuing context with its live
  // generation, and unattributed engine faults carry ctx_slot 0 with
  // generation 0 as the documented tile-level fallback (the endpoint
  // treats the abort by severity, not by fabricated identity).
`ifdef CN_VME_NATIVE
  localparam int unsigned FAULT_SOURCES = 8;
`else
  localparam int unsigned FAULT_SOURCES = 4;
`endif
  logic [FAULT_SOURCES-1:0] flt_valid;
  fault_t [FAULT_SOURCES-1:0] flt_vec;
  logic        flt_clear_ready;
  logic        flt_rec_valid;
  fault_t      flt_rec;
  logic        flt_rep_valid, flt_rep_ready;
  logic [4:0]  flt_rep_words;
  logic [1087:0] flt_rep_frame;
  // Latched first architectural/mode trap owner so core_tile_freeze never
  // misattributes a trapping Context to the live round-robin core_issue_ctx.
  logic        core_fault_owner_valid_q;
  logic [63:0] core_fault_owner_ctx_q;
  logic [15:0] core_fault_owner_gen_q;
  logic [31:0] core_fault_owner_seq_q;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      core_fault_owner_valid_q <= 1'b0;
      core_fault_owner_ctx_q   <= 64'd0;
      core_fault_owner_gen_q   <= 16'd0;
      core_fault_owner_seq_q   <= 32'd0;
    end else if (ep_reset_done) begin
      core_fault_owner_valid_q <= 1'b0;
      core_fault_owner_ctx_q   <= 64'd0;
      core_fault_owner_gen_q   <= 16'd0;
      core_fault_owner_seq_q   <= 32'd0;
    end else if (!core_fault_owner_valid_q) begin
      automatic logic cap;
      automatic logic [63:0] cap_ctx;
      automatic logic [15:0] cap_gen;
      automatic logic [31:0] cap_seq;
      cap = 1'b0;
      cap_ctx = 64'd0;
      cap_gen = 16'd0;
      cap_seq = 32'd0;
`ifdef CN_VME_NATIVE
      if (zvt_mode_fault) begin
        cap     = 1'b1;
        cap_ctx = 64'(zvt_mode_fault_owner);
        cap_gen = zvt_mode_fault_tag[60:45];
        cap_seq = zvt_mode_fault_tag[44:13];
      end
`endif
      if (!cap) begin
        for (int c = 0; c < CONTEXT_COUNT; c++) begin
          for (int l = 0; l < RETIRE_LANES; l++) begin
            automatic int s;
            s = c * RETIRE_LANES + l;
            if (!cap && rt_dbg_valid[s] && rt_owner_valid[s] && rt_dbg_trap[s]) begin
              cap     = 1'b1;
              cap_ctx = 64'(c);
              cap_gen = rt_owner_gen[s*16 +: 16];
              cap_seq = rt_owner_seq[s*32 +: 32];
            end
          end
        end
      end
      if (cap) begin
        core_fault_owner_valid_q <= 1'b1;
        core_fault_owner_ctx_q   <= cap_ctx;
        core_fault_owner_gen_q   <= cap_gen;
        core_fault_owner_seq_q   <= cap_seq;
      end
    end
  end
  // the helper fault pulse coincides with the consuming instruction edge, so
  // hx_owner/hx_ctx describe the faulting instruction's context exactly.
  always_comb begin
    automatic logic [63:0] freeze_ctx_slot;
    automatic logic [15:0] freeze_ctx_gen;
    automatic logic [31:0] freeze_op_seq;
    automatic logic        freeze_has_trap_now;
    flt_valid = '0;
    flt_vec   = '{default: '0};
    // source 0: memory bridge transport fault
    flt_valid[0] = mb_fault_pulse;
    flt_vec[0].owner.ctx.tile_id      = TILE_ID;
    flt_vec[0].owner.ctx.ctx_slot     = 64'd0;
    flt_vec[0].owner.ctx.ctx_generation = 64'd0;
    flt_vec[0].op_seq                 = 64'd0;
    flt_vec[0].code                   = mb_fault_code;
    flt_vec[0].source_id              = 64'd1;   // tile-local: memory bridge
    flt_vec[0].severity               = 64'd1;   // task-scoped abort
    flt_vec[0].engine_id              = 64'd2;
    flt_vec[0].offending_addr         = 64'd0;
    // source 1: scalar helper issue fault (C017 fault_code verbatim)
    flt_valid[1] = hx_fault;
    flt_vec[1].owner                  = hx_owner;
    flt_vec[1].op_seq                 = hx_fault_opseq;
    flt_vec[1].code                   = hx_fault_code;
    flt_vec[1].source_id              = 64'd2;   // tile-local: scalar core helpers
    flt_vec[1].severity               = 64'd1;
    flt_vec[1].engine_id              = 64'd1;
    flt_vec[1].offending_addr         = {32'd0, 8'(hx_fault_abi), 12'(hx_fault_csr), 12'd0};
    // source 2: install service fault
    flt_valid[2] = is_fault;
    flt_vec[2].owner.ctx.tile_id      = TILE_ID;
    flt_vec[2].owner.ctx.ctx_slot     = 64'd0;
    flt_vec[2].owner.ctx.ctx_generation = 64'd0;
    flt_vec[2].op_seq                 = 64'd0;
    flt_vec[2].code                   = is_fault_code;
    flt_vec[2].source_id              = 64'd3;   // tile-local: install service
    flt_vec[2].severity               = 64'd2;   // tile-scoped: residency integrity
    flt_vec[2].engine_id              = 64'd3;
    flt_vec[2].offending_addr         = 64'd0;
    // source 3: core architectural fault freeze. Resolve owner from real
    // trap/mode-fault attribution (never blindly from the live RR cursor).
    freeze_has_trap_now = 1'b0;
    freeze_ctx_slot     = 64'(core_issue_ctx);
    freeze_ctx_gen      = lc_gen_flat[core_issue_ctx*16 +: 16];
    freeze_op_seq       = 32'd0;
    if (core_fault_owner_valid_q) begin
      freeze_has_trap_now = 1'b1;
      freeze_ctx_slot     = core_fault_owner_ctx_q;
      freeze_ctx_gen      = core_fault_owner_gen_q;
      freeze_op_seq       = core_fault_owner_seq_q;
    end else begin
`ifdef CN_VME_NATIVE
      if (zvt_mode_fault) begin
        freeze_has_trap_now = 1'b1;
        freeze_ctx_slot     = 64'(zvt_mode_fault_owner);
        freeze_ctx_gen      = zvt_mode_fault_tag[60:45];
        freeze_op_seq       = zvt_mode_fault_tag[44:13];
      end
`endif
      if (!freeze_has_trap_now) begin
        for (int c = 0; c < CONTEXT_COUNT; c++) begin
          for (int l = 0; l < RETIRE_LANES; l++) begin
            automatic int s;
            s = c * RETIRE_LANES + l;
            if (!freeze_has_trap_now && rt_dbg_valid[s] && rt_owner_valid[s] && rt_dbg_trap[s]) begin
              freeze_has_trap_now = 1'b1;
              freeze_ctx_slot     = 64'(c);
              freeze_ctx_gen      = rt_owner_gen[s*16 +: 16];
              freeze_op_seq       = rt_owner_seq[s*32 +: 32];
            end
          end
        end
      end
      if (!freeze_has_trap_now) begin
        // If only one Context is accepted, attribute to that live Context
        // rather than an idle peer selected by RR.
        automatic int live_cnt;
        automatic int live_idx;
        live_cnt = 0;
        live_idx = 0;
        for (int c = 0; c < CONTEXT_COUNT; c++) begin
          if (ep_ctx_accepted[c]) begin
            live_cnt = live_cnt + 1;
            live_idx = c;
          end
        end
        if (live_cnt == 1) begin
          freeze_ctx_slot = 64'(live_idx);
          freeze_ctx_gen  = core_per_ctx_gen[live_idx*16 +: 16];
        end
      end
    end
`ifdef CN_VME_NATIVE
    // When VME decl/mode front already owns this fault (source 7), mask the
    // generic scalar freeze lane so first_fault_latch captures the exact
    // VME protocol fault record with source_id=8 / engine_id=6 / op_seq.
    flt_valid[3] = core_tile_freeze && !(|native_df_fault_pulse || |native_df_failed);
`else
    flt_valid[3] = core_tile_freeze;
`endif
    flt_vec[3].owner.ctx.tile_id        = TILE_ID;
    flt_vec[3].owner.ctx.ctx_slot       = freeze_ctx_slot;
    flt_vec[3].owner.ctx.ctx_generation = {48'd0, freeze_ctx_gen};
    if (freeze_ctx_slot < 64'(CONTEXT_COUNT)) begin
      flt_vec[3].owner.task_key         = ep_ctx_owner[int'(freeze_ctx_slot)].task_key;
    end
    flt_vec[3].op_seq                   = {32'd0, freeze_op_seq};
    flt_vec[3].code                     = 64'd6;   // FC_ENGINE_INTERNAL_FAULT
    flt_vec[3].source_id                = 64'd4;   // tile-local: scalar core
    flt_vec[3].severity                 = 64'd1;
    flt_vec[3].engine_id                = 64'd1;
    flt_vec[3].offending_addr           = 64'd0;
`ifdef CN_VME_NATIVE
    // source 4: vector DBus owner-exact error sideband (task-scoped)
    flt_valid[4] = |vec_err_valid;
    flt_vec[4] = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      if (vec_err_valid[c] && (flt_valid[4])) begin
        flt_vec[4].owner.ctx.tile_id        = TILE_ID;
        flt_vec[4].owner.ctx.ctx_slot       = 64'(c);
        flt_vec[4].owner.ctx.ctx_generation = 64'(vec_err_owner[c].ctx_generation);
        flt_vec[4].owner.task_key           = ep_ctx_owner[c].task_key;
        flt_vec[4].op_seq                   = 64'(vec_err_owner[c].owner_op_seq);
        flt_vec[4].code                     = {60'd0, vec_err_code[c]};
        flt_vec[4].source_id                = 64'd5;
        flt_vec[4].severity                 = 64'd1;
        flt_vec[4].engine_id                = 64'd4;
      end
    end
    // source 5: native mover validation/fault (task-scoped)
    flt_valid[5] = |mv_fault;
    flt_vec[5] = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      if (mv_fault[c] && flt_valid[5]) begin
        flt_vec[5].owner.ctx.tile_id        = TILE_ID;
        flt_vec[5].owner.ctx.ctx_slot       = 64'(c);
        flt_vec[5].owner.ctx.ctx_generation = ep_ctx_owner[c].ctx.ctx_generation;
        flt_vec[5].owner.task_key           = ep_ctx_owner[c].task_key;
        flt_vec[5].code                     = 64'd6; // engine internal / descriptor set
        flt_vec[5].source_id                = 64'd6;
        flt_vec[5].severity                 = 64'd1;
        flt_vec[5].engine_id                = 64'd5;
      end
    end
    // source 6: native VME engine invariant (policy/range/settle/flags window)
    flt_valid[6] = native_engine_fault;
    flt_vec[6] = '0;
    flt_vec[6].owner.ctx.tile_id = TILE_ID;
    flt_vec[6].code       = {56'd0, native_engine_fault_code};
`ifdef CN_CU_EXEC_N1
    if (cu_exec_session_i && (cu_comp_refused || cu_comp_collision || cu_stale_terminal
`ifdef CN_CU_R5_EXEC
        || cu_fill_fault || |cu_reply.fault
`endif
        )) begin
      flt_valid[6] = 1'b1;
      flt_vec[6].code = c034_reset_pkg::FC_ENGINE_INTERNAL_FAULT;
    end
`endif
    flt_vec[6].source_id  = 64'd7;
    flt_vec[6].severity   = 64'd2;   // tile-scoped: internal invariant
    flt_vec[6].engine_id  = 64'd6;
    // source 7: native VME mode/declaration protocol fault (F1..F8, task-scoped)
    flt_valid[7] = |native_df_fault_pulse;
    flt_vec[7] = '0;
    begin
      automatic logic df_picked;
      df_picked = 1'b0;
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (!df_picked && native_df_fault_pulse[c]) begin
          df_picked = 1'b1;
          flt_vec[7].owner.ctx.tile_id        = TILE_ID;
          flt_vec[7].owner.ctx.ctx_slot       = 64'(c);
          flt_vec[7].owner.ctx.ctx_generation = {48'd0, core_per_ctx_gen[c*16 +: 16]};
          flt_vec[7].owner.task_key           = ep_ctx_owner[c].task_key;
          flt_vec[7].op_seq                   = {32'd0, native_df_fault_op_seq[c]};
          flt_vec[7].code                     = 64'd6; // CN_FAULT_CODE_ENGINE_INTERNAL_FAULT
          flt_vec[7].source_id                = 64'd8; // tile-local: VME mode/decl front
          flt_vec[7].severity                 = 64'd1; // task-scoped abort
          flt_vec[7].engine_id                = 64'd6; // VME engine
          flt_vec[7].offending_addr           = {54'd0, native_df_fault_group[c], native_df_fault_code[c]};
        end
      end
    end
`endif
  end

  first_fault_latch #(
    .SOURCES(FAULT_SOURCES), .COUNTER_BITS(32), .TILE_ID(TILE_ID)
  ) u_first_fault (
    .clk_i(clk), .rst_ni(rst_n),
    // the reset segment closes the capture gate: during DRAIN/INVALIDATE a
    // fresh fault is suppressed (counted), never re-latched over the record
    // the reset machinery is retiring.
    .reset_active_i(ep_reset_active), .reset_done_i(ep_reset_done),
    .fault_valid_i(flt_valid), .fault_i(flt_vec),
    .record_valid_o(flt_rec_valid), .record_o(flt_rec),
    .report_valid_o(flt_rep_valid), .report_ready_i(flt_rep_ready),
    // the ack is authorized by the latch ONLY against the tile_id the
    // FAULT_ACK frame actually carries: the frame's tile rides the pulse
    // (never the local TILE_ID, which would accept a wrong-tile ack).
    .ack_valid_i(fc_fault_ack), .ack_tile_i(fc_fault_ack_tile),
    .priv_clear_i(1'b0), .clear_ready_o(flt_clear_ready),
    .suppressed_o(), .suppressed_seen_o()
  );

  // FAULT_REPORT T2G frame: the sealed 4-word header + 8 payload words,
  // wire order per cn_offsets.svh. The header is complete exactly like
  // every other producer on this link: the sealed schema requires
  // payload_words to equal the layout (the Group's wire unpack rejects a
  // zero count with LENGTH_MISMATCH, which would drop the report there).
  // message_seq (word 2) and header_reserved (word 3) stay zero.
  assign flt_rep_words = 5'(CN_HEADER_WORDS + CN_WORDS_FAULT_REPORT);
  always_comb begin
    flt_rep_frame = '0;
    flt_rep_frame[0*64 +: 64] = 64'(CN_MSG_FAULT_REPORT);
    flt_rep_frame[1*64 +: 64] = 64'(CN_WORDS_FAULT_REPORT);
    flt_rep_frame[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_TILE_ID)*64 +: 64] = TILE_ID;
    flt_rep_frame[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_CTX_SLOT)*64 +: 64] = flt_rec.owner.ctx.ctx_slot;
    flt_rep_frame[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_CTX_GENERATION)*64 +: 64] = flt_rec.owner.ctx.ctx_generation;
    flt_rep_frame[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_CODE)*64 +: 64] = flt_rec.code;
    flt_rep_frame[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_SEVERITY)*64 +: 64] = flt_rec.severity;
    flt_rep_frame[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_SOURCE_ID)*64 +: 64] = flt_rec.source_id;
    flt_rep_frame[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_ENGINE_ID)*64 +: 64] = flt_rec.engine_id;
    flt_rep_frame[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_OP_SEQ)*64 +: 64] = flt_rec.op_seq;
  end

  // CTRL T2G arbitration: endpoint traffic first, then FAULT_REPORT, then
  // the forward consumer's responses. The fault report is single-shot per
  // latched record (report_fired inside the latch), so the priority position
  // cannot starve live traffic.
  // The CTRL link merges three producer classes (endpoint traffic, the fault
  // report, the forward consumer's responses) whose internal word-2 spaces
  // are unrelated, so C017 contiguity can only exist at this merge: it is the
  // single serialization point of the link. Every CTRL frame is stamped with
  // the one departure counter exactly here, overwriting whatever the producer
  // carried (the endpoint fifo's own stamp included); the counter increments
  // only on the accepting edge, so the per-channel sequence is gapless in
  // departure order under any interleaving or backpressure.
  logic [63:0] ctrl_tx_seq;
  logic [1087:0] ctrl_mux_frame;
  always_comb begin
    ctrl_mux_frame = ep_t2g_valid[0] ? ep_t2g_frame[0 +: 1088] :
                     flt_rep_valid   ? flt_rep_frame           : fc_resp_frame;
    ctrl_mux_frame[2*64 +: 64] = ctrl_tx_seq;
  end
  assign t2g_valid[0] = ep_t2g_valid[0] || flt_rep_valid || fc_resp_valid;
  assign t2g_words_flat[0 +: 5] = ep_t2g_valid[0] ? ep_t2g_words[0 +: 5] :
                                  flt_rep_valid    ? flt_rep_words        : fc_resp_words;
  assign t2g_frame_flat[0 +: 1088] = ctrl_mux_frame;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) ctrl_tx_seq <= 64'd0;
    else if (t2g_valid[0] && t2g_ready[0]) ctrl_tx_seq <= ctrl_tx_seq + 64'd1;
  end
  assign ep_t2g_ready[0] = t2g_ready[0];
  assign flt_rep_ready = !ep_t2g_valid[0] && t2g_ready[0];
  assign fc_resp_ready = !ep_t2g_valid[0] && !flt_rep_valid && t2g_ready[0];
  // EVENT T2G passthrough
  assign t2g_valid[1] = ep_t2g_valid[1];
  assign t2g_words_flat[5 +: 5] = ep_t2g_words[5 +: 5];
  assign t2g_frame_flat[1088 +: 1088] = ep_t2g_frame[1088 +: 1088];
  assign ep_t2g_ready[1] = t2g_ready[1];
  // PROGRAM T2G from the program bridge
  assign t2g_valid[2] = pb_t2g_valid;
  assign t2g_words_flat[10 +: 5] = pb_t2g_words;
  assign t2g_frame_flat[2176 +: 1088] = pb_t2g_frame;
  assign pb_t2g_ready = t2g_ready[2];

  // ==================================================================
  // lsu_mslot + scalar memory adaptation
  // ==================================================================
  c031_lsu_pkg::request_t    lsu_req  [CONTEXT_COUNT];
  c031_lsu_pkg::completion_t lsu_rsp  [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0] lsu_req_valid, lsu_req_ready, lsu_rsp_valid, lsu_rsp_ready;
  window_t     lsu_windows [NSLOTS];
  logic        lsu_cfg_valid, lsu_cfg_ready, lsu_cfg_reject;
  logic [31:0] lsu_cfg_ctx;
  logic [15:0] lsu_cfg_gen;
  spm_request_t  spm_req [CONTEXT_COUNT];
  spm_response_t spm_rsp [CONTEXT_COUNT];
  logic [31:0] lsu_outstanding [CONTEXT_COUNT];
  logic [63:0] lsu_terminal_c [CONTEXT_COUNT];
  cache_port_request_t  cp_bank_req;
  cache_port_response_t cp_bank_rsp;
  logic [CONTEXT_COUNT-1:0] cache_req_valid, cache_req_ready, cache_rsp_valid, cache_rsp_ready;
  cache_request_t  cache_req [CONTEXT_COUNT];
  cache_response_t cache_rsp [CONTEXT_COUNT];

`ifdef VERILATOR
  logic t09_take, t09_busy, t09_done, t09_deliver;
  logic [31:0] t09_remaining;
  c031_lsu_pkg::completion_t t09_saved;
  assign t09_take = rst_n && t09_hold_load_cycles_i != 0 && !t09_done && !t09_busy &&
                    lsu_rsp_valid[0] && !lsu_rsp[0].write &&
                    lsu_rsp[0].final_state == c031_lsu_pkg::COMPLETED;
  assign t09_deliver = t09_busy && smem_rsp_valid[0] && smem_rsp_ready[0];
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      t09_busy <= 1'b0;
      t09_done <= 1'b0;
      t09_remaining <= '0;
      t09_saved <= '0;
    end else if (t09_take) begin
      // The LSU completes its real handshake now. Keep the unmodified response in this
      // one-entry delay slot; the Core must not see its writeback until the release edge.
      t09_saved <= lsu_rsp[0];
      t09_busy <= 1'b1;
      t09_remaining <= t09_hold_load_cycles_i - 1;
    end else if (t09_deliver) begin
      t09_busy <= 1'b0;
      t09_done <= 1'b1;
    end else if (t09_busy && t09_remaining != 0) t09_remaining <= t09_remaining - 1;
  end
`endif
`ifdef CN_CU_V4_EXEC
  // V4-10 verification-only delay controls for scalar read/write and vector
  // read launch. Zero is transparent; counters reset only when the targeted
  // request is absent so downstream backpressure cannot cause oscillation.
  logic [CONTEXT_COUNT-1:0] cu_v4_wait_sread,cu_v4_wait_swrite,cu_v4_wait_vread;
  logic [CONTEXT_COUNT-1:0] cu_v4_hold_sread,cu_v4_hold_swrite,cu_v4_hold_vread;
  logic [CONTEXT_COUNT-1:0] cu_v4_shold;
  logic [31:0] cu_v4_sread_age [CONTEXT_COUNT];
  logic [31:0] cu_v4_swrite_age [CONTEXT_COUNT];
  logic [31:0] cu_v4_vread_age [CONTEXT_COUNT];
`endif
  // core req -> lsu req adaptation
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_smem
`ifdef CN_CU_R5_EXEC
    // Only gate the first W4 acceptance. The scalar record (including
    // all of its bank pieces) and its completion then drain independently.
    assign cu_store_valid[c][0]=smem_req_valid[c] && lsu_req[c].write && !lsu_req[c].fence;
    assign cu_store_gen[c][0]=lsu_req[c].owner.ctx_generation;
    assign cu_store_addr[c][0]=lsu_req[c].address;
    assign cu_store_mask[c][0]=lsu_req[c].owner.ctx_slot==32'(c) ?
                               (32'd1 << lsu_req[c].byte_count)-32'd1 : '0;
`ifdef CN_CU_V4_EXEC
    assign cu_v4_store_seq[c][0]=lsu_req[c].owner.owner_op_seq;
    assign cu_v4_wait_sread[c]=cu_exec_session_i && (cu_test_action_i < 5'(CONTEXT_COUNT)) &&
        (int'(cu_test_action_i) == c) && smem_req_valid[c] &&
        !lsu_req[c].write && !lsu_req[c].fence &&
        (lsu_req[c].owner.owner_op_seq == cu_test_value_i);
    assign cu_v4_wait_swrite[c]=cu_exec_session_i && (cu_test_action_i < 5'(CONTEXT_COUNT)) &&
        (int'(cu_test_action_i) == c) && smem_req_valid[c] &&
        lsu_req[c].write && !lsu_req[c].fence &&
        (lsu_req[c].owner.owner_op_seq == cu_test_value_i);
    assign cu_v4_hold_sread[c]=cu_v4_wait_sread[c] && (cu_v4_sread_age[c] < cu_v4_sread_hold_i);
    assign cu_v4_hold_swrite[c]=cu_v4_wait_swrite[c] && (cu_v4_swrite_age[c] < cu_v4_swrite_hold_i);
    assign cu_v4_shold[c]=cu_v4_hold_sread[c] || cu_v4_hold_swrite[c];
    always_ff @(posedge clk) begin
      if (!rst_n || !cu_v4_wait_sread[c]) cu_v4_sread_age[c] <= 32'd0;
      else if (cu_v4_hold_sread[c]) cu_v4_sread_age[c] <= cu_v4_sread_age[c] + 32'd1;
      if (!rst_n || !cu_v4_wait_swrite[c]) cu_v4_swrite_age[c] <= 32'd0;
      else if (cu_v4_hold_swrite[c]) cu_v4_swrite_age[c] <= cu_v4_swrite_age[c] + 32'd1;
    end
    assign lsu_req_valid[c]=smem_req_valid[c] && !cu_store_hold[c][0] && !cu_v4_shold[c];
    assign smem_req_ready[c]=lsu_req_ready[c] && !cu_store_hold[c][0] && !cu_v4_shold[c];
`else
    assign lsu_req_valid[c]=smem_req_valid[c] && !cu_store_hold[c][0];
    assign smem_req_ready[c]=lsu_req_ready[c] && !cu_store_hold[c][0];
`endif
`else
    assign lsu_req_valid[c] = smem_req_valid[c];
    assign smem_req_ready[c] = lsu_req_ready[c];
`endif
    assign lsu_req[c] = '{
      owner: '{
        ctx_slot: smem_req_owner_slot[c*32 +: 32],
        ctx_generation: smem_req_owner_gen[c*16 +: 16],
        owner_op_seq: smem_req_owner_seq[c*32 +: 32],
        subop_id: smem_req_owner_subop[c*8 +: 8]
      },
      pc: smem_req_pc[c*32 +: 32],
      address: smem_req_addr[c*32 +: 32],
      data: smem_req_data[c*32 +: 32],
      rd: smem_req_rd[c*5 +: 5],
      byte_count: smem_req_bc[c*3 +: 3],
      write: smem_req_write[c],
      unsigned_load: smem_req_uload[c],
      float_reg: smem_req_flt[c],
      fence: smem_req_fence[c]
    };
    c031_lsu_pkg::completion_t delivered;
`ifdef VERILATOR
    if (c == 0) begin : g_t09_delay
      assign smem_rsp_valid[c] = t09_busy ? t09_remaining == 0 : lsu_rsp_valid[c] && !t09_take;
      assign lsu_rsp_ready[c] = !t09_busy && (t09_take || smem_rsp_ready[c]);
      assign delivered = t09_busy ? t09_saved : lsu_rsp[c];
    end else begin : g_normal_response
`endif
      assign smem_rsp_valid[c] = lsu_rsp_valid[c];
      assign lsu_rsp_ready[c] = smem_rsp_ready[c];
      assign delivered = lsu_rsp[c];
`ifdef VERILATOR
    end
`endif
    assign smem_rsp_owner_slot[c*32 +: 32] = delivered.owner.ctx_slot;
    assign smem_rsp_owner_gen[c*16 +: 16]  = delivered.owner.ctx_generation;
    assign smem_rsp_owner_seq[c*32 +: 32]  = delivered.owner.owner_op_seq;
    assign smem_rsp_owner_subop[c*8 +: 8]  = delivered.owner.subop_id;
    assign smem_rsp_pc[c*32 +: 32]   = delivered.pc;
    assign smem_rsp_data[c*32 +: 32] = delivered.data;
    assign smem_rsp_rd[c*5 +: 5]     = delivered.rd;
    assign smem_rsp_write[c]         = delivered.write;
    assign smem_rsp_flt[c]           = delivered.float_reg;
    assign smem_rsp_final[c*2 +: 2]  = delivered.final_state;
    assign smem_rsp_err[c*4 +: 4]    = delivered.error;
  end

`ifdef CN_VME_NATIVE
  always_comb vdbus_owner = '{ctx_slot: dbus_owner_slot,
                              ctx_generation: dbus_owner_gen,
                              owner_op_seq: dbus_owner_seq,
                              subop_id: dbus_owner_subop};
  assign vec_cancel = core_cancel_valid | ep_ctx_cancelled;
  // lsu_mslot.cancel_i is a one-cycle snapshot edge (refuses ingress on that
  // single edge only); wiring sticky level-high vec_cancel would block already-
  // dispatched scalar LSU beats forever during cancel drain.
  logic [CONTEXT_COUNT-1:0] vec_cancel_q, lsu_cancel_pulse;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) vec_cancel_q <= '0;
    else        vec_cancel_q <= vec_cancel;
  end
  assign lsu_cancel_pulse = vec_cancel & ~vec_cancel_q;
  assign vec_err_ready = {CONTEXT_COUNT{1'b1}};
  // The endpoint must retain the owner from STOP through the output transfer
  // and accepted OUTPUT_READY, not just while an MFE descriptor is in flight.
  // Do not feed this back into Core.execDrained: that starts the output move.
`ifdef CN_CU_EXEC_N1
  assign ep_launch_pending = core_pending_launch | mv_work_pending | cu_outstanding;
`else
  assign ep_launch_pending = core_pending_launch | mv_work_pending;
`endif

`ifdef CN_CU_EXEC_N1
  // Backpressure the return of an old read, or the FIRST acceptance of
  // a store. Once accepted, every store compound drains without a gate.
  logic [CONTEXT_COUNT-1:0] cu_bridge_ready,cu_bridge_valid;
  logic [31:0] cu_read_age,cu_write_age;
  // Target the old vector operation by its dynamic program sequence, not
  // by cycle or by assuming how long the earlier MAC stream takes.
  wire cu_hold_target=cu_vheld && u_vec_bridge.cur_owner.owner_op_seq==cu_test_value_i;
  wire cu_wait_read=cu_hold_target && !cu_vwrite && |vec_rsp_valid;
  wire cu_wait_write=cu_hold_target && cu_vwrite;
  wire cu_hold_rsp=cu_wait_read && cu_read_age<cu_read_hold_i;
  wire cu_hold_req=cu_wait_write && cu_write_age<cu_write_hold_i;
`ifdef CN_CU_MULTI
  // One irrevocable response, two consumers. Withhold the transfer from
  // both until the authorized operand ingress can accept this exact row.
  wire cu_wait_rsp=cu_hold_rsp || cu_fill_stall;
`elsif CN_CU_R5_EXEC
  wire cu_wait_rsp=cu_hold_rsp || cu_fill_stall;
`else
  wire cu_wait_rsp=cu_hold_rsp;
`endif
  always_ff @(posedge clk) begin
    if(!rst_n || !cu_wait_write) cu_write_age<=0;
    else if(cu_hold_req) cu_write_age<=cu_write_age+1;
    if(!rst_n || !cu_hold_rsp) cu_read_age<=0;
    else cu_read_age<=cu_read_age+1;
  end
`ifdef CN_CU_R5_EXEC
  logic [CONTEXT_COUNT-1:0] cu_launch_enable;
  for (genvar c=0;c<CONTEXT_COUNT;c++) begin : g_cu_store_launch
    // The held DBus owner survives into B_WAIT, but vec_req is offered
    // only in B_LAUNCH. Never use the next Core payload for its enables.
    assign cu_store_valid[c][1]=cu_bridge_valid[c] && vec_req[c].write;
    assign cu_store_gen[c][1]=vec_req[c].owner.ctx_generation;
    assign cu_store_addr[c][1]=vec_req[c].address;
    assign cu_store_mask[c][1]=vec_req[c].owner.ctx_slot==32'(c) &&
        vec_req[c].size!=0 && vec_req[c].size<=32 ? vec_req[c].wmask : '0;
`ifdef CN_CU_V4_EXEC
    assign cu_v4_store_seq[c][1]=vec_req[c].owner.owner_op_seq;
    assign cu_v4_wait_vread[c]=cu_exec_session_i && (cu_test_action_i < 5'(CONTEXT_COUNT)) &&
        (int'(cu_test_action_i) == c) && cu_bridge_valid[c] && !vec_req[c].write &&
        (vec_req[c].owner.owner_op_seq == cu_test_value_i);
    assign cu_v4_hold_vread[c]=cu_v4_wait_vread[c] && (cu_v4_vread_age[c] < cu_v4_vread_hold_i);
    always_ff @(posedge clk) begin
      if (!rst_n || !cu_v4_wait_vread[c]) cu_v4_vread_age[c] <= 32'd0;
      else if (cu_v4_hold_vread[c]) cu_v4_vread_age[c] <= cu_v4_vread_age[c] + 32'd1;
    end
    assign cu_launch_enable[c]=!cu_hold_req && !cu_store_hold[c][1] && !cu_v4_hold_vread[c];
`else
    assign cu_launch_enable[c]=!cu_hold_req && !cu_store_hold[c][1];
`endif
  end
  assign vec_valid=cu_bridge_valid & cu_launch_enable;
`else
  assign vec_valid=cu_hold_req ? '0 : cu_bridge_valid;
`endif
  assign vec_rsp_ready=cu_wait_rsp ? '0 : cu_bridge_ready;
`endif
  vec_dbus_bridge #(.CONTEXT_COUNT(CONTEXT_COUNT)) u_vec_bridge (
    .clk(clk), .rst_n(rst_n),
    .vdbus_valid_i(vdbus_valid), .vdbus_ready_o(vdbus_ready),
    .vdbus_write_i(vdbus_write), .vdbus_pc_i(vdbus_pc),
    .vdbus_addr_i(vdbus_addr), .vdbus_size_i(vdbus_size),
    .vdbus_wdata_i(vdbus_wdata), .vdbus_wmask_i(vdbus_wmask),
    .vdbus_owner_i(vdbus_owner), .vdbus_rdata_o(vdbus_rdata),
`ifdef CN_CU_EXEC_N1
`ifdef CN_CU_R5_EXEC
    .vec_valid_o(cu_bridge_valid), .vec_ready_i(vec_ready & cu_launch_enable), .vec_req_o(vec_req),
`else
    .vec_valid_o(cu_bridge_valid), .vec_ready_i(cu_hold_req ? '0 : vec_ready), .vec_req_o(vec_req),
`endif
    .vec_rsp_valid_i(cu_wait_rsp ? '0 : vec_rsp_valid), .vec_rsp_ready_o(cu_bridge_ready),
`else
    .vec_valid_o(vec_valid), .vec_ready_i(vec_ready), .vec_req_o(vec_req),
    .vec_rsp_valid_i(vec_rsp_valid), .vec_rsp_ready_o(vec_rsp_ready),
`endif
    .vec_rsp_i(vec_rsp),
`ifdef CN_CU_EXEC_N1
    .cu_held_valid_o(cu_vheld),.cu_held_write_o(cu_vwrite),.cu_held_ctx_o(cu_vctx),
    .cu_held_addr_o(cu_vaddr),.cu_held_bytes_o(cu_vbytes),
`ifdef CN_CU_MULTI
    .cu_held_owner_o(cu_vec_owner),
`elsif CN_CU_R5_EXEC
    .cu_held_owner_o(cu_vec_owner),
`endif
`endif
    .cancel_i(vec_cancel), .outstanding_o(vec_outstanding),
    .drain_o(vec_drain), .err_valid_o(vec_err_valid),
    .err_ready_i(vec_err_ready), .err_code_o(vec_err_code),
    .err_owner_o(vec_err_owner), .accepted_o(),
    .completed_o(), .cancelled_o(),
    .fault_o(), .invariant_error_o(vec_bridge_inv)
  );
`endif

  lsu_mslot #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .WINDOW_COUNT(NSLOTS)
  ) u_lsu (
    .clk, .rst_n,
    .req_valid_i(lsu_req_valid), .req_ready_o(lsu_req_ready), .req_i(lsu_req),
    .rsp_valid_o(lsu_rsp_valid), .rsp_ready_i(lsu_rsp_ready), .rsp_o(lsu_rsp),
`ifdef CN_VME_NATIVE
    .cancel_i(lsu_cancel_pulse), .cancel_generation_i(lsu_cancel_gen),
`else
    .cancel_i({CONTEXT_COUNT{1'b0}}), .cancel_generation_i('{default: '0}),
`endif
    .config_valid_i(lsu_cfg_valid), .config_ready_o(lsu_cfg_ready),
    .config_reject_o(lsu_cfg_reject),
    .config_context_i(lsu_cfg_ctx), .config_generation_i(lsu_cfg_gen),
    .config_windows_i(lsu_windows),
    // The L1 profile issue gate binds the native variant too (C036
    // GATE_NOTIFY -> C040e gate consumer; C013: the profile gate only holds
    // NEW data issue). It gates the launch of scalar window records, cache
    // requests and vector acquires; an accepted in-flight owner keeps its
    // bank port and drains, and the LSU request/config handshakes stay open.
    // The begin_launch cold-sync opens the gate before any task work, so
    // native execution does not depend on bypassing it.
    .issue_enable_i(fc_gate_open),
    .cp_i(cp_bank_req), .cp_o(cp_bank_rsp),
    .cache_quiescent_i(1'b1),
    .profile_valid_i(1'b0), .profile_index_i('0), .profile_generation_i('0),
    .profile_ack_o(), .profile_reject_o(), .bank_profile_o(),
    .cache_req_valid_o(cache_req_valid), .cache_req_ready_i(cache_req_ready),
    .cache_req_o(cache_req),
    .cache_rsp_valid_i(cache_rsp_valid), .cache_rsp_ready_o(cache_rsp_ready),
    .cache_rsp_i(cache_rsp),
    .spm_req_i(spm_req), .spm_rsp_o(spm_rsp),
`ifdef CN_VME_NATIVE
    .vec_req_valid_i(vec_valid), .vec_req_ready_o(vec_ready), .vec_req_i(vec_req),
    .vec_rsp_valid_o(vec_rsp_valid), .vec_rsp_ready_i(vec_rsp_ready), .vec_rsp_o(vec_rsp),
    .vec_accepted_o(), .vec_terminal_o(),
    .vec_fault_o(), .vec_busy_o(),
`else
    .vec_req_valid_i('0), .vec_req_ready_o(), .vec_req_i(),
    .vec_rsp_valid_o(), .vec_rsp_ready_i('0), .vec_rsp_o(),
    .vec_accepted_o(), .vec_terminal_o(), .vec_fault_o(), .vec_busy_o(),
`endif
    .inv_valid_i(ep_inv_valid), .inv_ready_o(ep_inv_ready),
    .inv_bank_i(ep_inv_bank), .inv_addr_i(ep_inv_addr), .inv_len_i(ep_inv_len),
    .inv_ack_o(ep_inv_ack), .inv_rej_o(ep_inv_rej), .inv_rej_code_o(),
    .outstanding_o(lsu_outstanding), .accepted_o(), .terminal_o(lsu_terminal_c),
    .wait_bank_o(), .wait_mshr_o(), .stale_o(),
    .spm_accepted_o(), .spm_terminal_o(),
    .bank_busy_o(),
`ifdef CN_CU_V4_EXEC
    .s_vis_valid_o(cu_v4_s_vis_valid_u),
    .s_vis_gen_o(cu_v4_s_vis_gen_u),
    .s_vis_pc_o(cu_v4_s_vis_pc_u),
    .s_vis_addr_o(cu_v4_s_vis_addr_u),
    .s_vis_bc_o(cu_v4_s_vis_bc_u),
    .v_vis_valid_o(cu_v4_v_vis_valid_u),
    .v_vis_gen_o(cu_v4_v_vis_gen_u),
    .v_vis_pc_o(cu_v4_v_vis_pc_u),
    .v_vis_addr_o(cu_v4_v_vis_addr_u),
    .v_vis_mask_o(cu_v4_v_vis_mask_u),
`endif
    .invariant_error_o()
  );

  // cache path instantiated for structural completeness; windows are never
  // cached in this tile so it stays quiescent.
  logic        cp_mem_req_valid, cp_mem_req_ready, cp_mem_rsp_valid, cp_mem_rsp_ready;
  memory_request_t  cp_mem_req;
  memory_response_t cp_mem_rsp;
  logic        cp_term_valid, cp_term_ready;
  memory_terminal_t cp_term;

  lsu_cache_path #(
    .CONTEXT_COUNT(CONTEXT_COUNT)
  ) u_cache (
    .clk, .rst_n,
    .req_valid_i(cache_req_valid), .req_ready_o(cache_req_ready), .req_i(cache_req),
    .rsp_valid_o(cache_rsp_valid), .rsp_ready_i(cache_rsp_ready), .rsp_o(cache_rsp),
    .cancel_i({CONTEXT_COUNT{1'b0}}), .cancel_generation_i('{default: '0}),
    .config_valid_i(1'b0), .config_ready_o(), .config_done_o(), .config_error_o(),
    .config_profile_i('0), .config_generation_i('0), .bank_profile_i('0),
    .cp_o(cp_bank_req), .cp_i(cp_bank_rsp), .cache_quiescent_o(),
    .mem_req_valid_o(cp_mem_req_valid), .mem_req_ready_i(cp_mem_req_ready),
    .mem_req_o(cp_mem_req),
    .mem_rsp_valid_i(cp_mem_rsp_valid), .mem_rsp_ready_o(cp_mem_rsp_ready),
    .mem_rsp_i(cp_mem_rsp),
    .term_valid_o(cp_term_valid), .term_ready_i(cp_term_ready), .term_o(cp_term),
    .outstanding_o(), .wait_mshr_o(cp_wait_mshr), .merged_o(), .invariant_error_o(cp_inv_err)
  );
  logic [63:0] cp_wait_mshr [CONTEXT_COUNT];
  logic cp_inv_err;

  // ==================================================================
  // scalar helper adapter (single shared issue point)
  // ==================================================================
  // C049: the adapter sees the launch table of the presenting Context at the
  // tile's helper capacity (LC_DESC_SLOTS), so a 3-record RVV frame set
  // (two inputs + one output) is selectable by index; the per-Task runtime
  // domain stays the endpoint's own desc_count via desc_count_i.
  scalar_desc_t hx_launch_desc [LC_DESC_SLOTS];
  event_key_t   hx_wait_events [LC_DESC_SLOTS];
  logic         hx_mfe_desc_valid, hx_mfe_desc_ready, mfe_hx_ready_raw;
  mfe_desc_t    hx_mfe_desc;

  // C049 helper MFE_SUBMIT memory-order interlock. An accepted descriptor's
  // local leg reads/writes Frame bytes through mfe_l1_port, a second
  // requester on the same l1_bank as the kernel's scalar and vector stores.
  // The Core presents the carrier at Dispatch with no memory-order term, so
  // the adapter's own backpressure (the ABI's designated stall point) holds
  // acceptance until every OLDER memory obligation of the presenting
  // Context has genuinely settled: perCtxBackendDrained (ROB partition
  // empty — vector stores retire only after their DBus emission and scalar
  // stores on their transport storeComplete — plus RF/fetch/LSU-record
  // drain) AND, in the native build, the vector DBus bridge drained with
  // nothing outstanding. This is the same fact set the C048 native mover's
  // final-store gate consumes; a momentary vec-busy=0 is never the check.
  // Deadlock-free: retirement of older instructions never depends on the
  // held head, and nothing new can allocate behind it (per-Context issue
  // is in order).
  logic [CONTEXT_COUNT-1:0] hx_mfe_drain_ok;
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
`ifdef CN_VME_NATIVE
      hx_mfe_drain_ok[c] = core_backend_drained[c] && vec_drain[c] && !vec_outstanding[c];
`else
      hx_mfe_drain_ok[c] = core_backend_drained[c];
`endif
    end
  end

  logic         hx_wait_valid, hx_wait_all, hx_wait_ready, hx_wait_reject;
  logic         hx_wait_dok, hx_wait_dfail, hx_wait_park;
  context_key_t hx_wait_ctx;
  word_t        hx_wait_count;
  event_key_t [3:0] hx_wait_keys;
`ifdef CN_VME_NATIVE
  logic       reg_wait_valid, reg_wait_all, reg_wait_ready, reg_wait_reject;
  context_key_t reg_wait_ctx;
  word_t      reg_wait_count;
  event_key_t [3:0] reg_wait_keys;
  logic       ev_wait_ready, ev_wait_reject, ev_wait_dok, ev_wait_dfail, ev_wait_park;
`endif
  logic         hx_phase_valid, hx_phase_ready;
  c033_event_pkg::owner_t       hx_phase_owner;
  logic         hx_phase_dir;
  word_t        hx_phase_seq;
  logic         hx_ret_valid;
  cmd_kind_t    hx_ret_kind;
  c033_event_pkg::owner_t       hx_ret_owner;
  logic         hx_fault;
  word_t        hx_fault_code;
  logic [3:0]   hx_fault_abi;
  logic [11:0]  hx_fault_csr;
  word_t        hx_fault_opseq;
  logic         hx_ret_exec, hx_ret_noold, hx_ret_region, hx_ret_reclaimed, hx_ret_w4closed;
  // per-context adapter views muxed by owner ctx_slot
  logic [CONTEXT_COUNT-1:0] hx_phase_valid_perctx, hx_phase_dir_perctx;
  logic [CONTEXT_COUNT-1:0] ep_phase_probe;
  c033_event_pkg::owner_t [CONTEXT_COUNT-1:0] hx_phase_owner_perctx;

  // launch table mux: the adapter sees the tables of the presenting context
  logic [31:0] lc_desc_dir [CONTEXT_COUNT][LC_DESC_SLOTS];
  logic [31:0] lc_desc_bid [CONTEXT_COUNT][LC_DESC_SLOTS];
  logic [31:0] lc_desc_bgen [CONTEXT_COUNT][LC_DESC_SLOTS];
  logic [31:0] lc_desc_boff [CONTEXT_COUNT][LC_DESC_SLOTS];
  logic [31:0] lc_desc_loff [CONTEXT_COUNT][LC_DESC_SLOTS];
  logic [31:0] lc_desc_bytes [CONTEXT_COUNT][LC_DESC_SLOTS];
  event_key_t  lc_wait_events [CONTEXT_COUNT][LC_DESC_SLOTS];

   wire hx_ctx = CONTEXT_COUNT == 1 ? 1'b0 : nx_owner_ctx_slot;
  // the presenting Context's actual sealed table length (endpoint desc_count)
  logic [31:0] hx_desc_count;
  assign hx_desc_count = ep_launch_count[hx_ctx*64 +: 64][31:0];
  always_comb begin
    for (int k = 0; k < LC_DESC_SLOTS; k++) begin
      hx_launch_desc[k] = '{
        dir_in: lc_desc_dir[hx_ctx][k][0],
        binding_id: lc_desc_bid[hx_ctx][k],
        binding_generation: lc_desc_bgen[hx_ctx][k],
        binding_offset: lc_desc_boff[hx_ctx][k],
        local_off: lc_desc_loff[hx_ctx][k],
        bytes: lc_desc_bytes[hx_ctx][k]
      };
      hx_wait_events[k] = lc_wait_events[hx_ctx][k];
    end
  end

  // full owner: core identity + endpoint task identity of the presenting context
  c033_event_pkg::owner_t hx_owner;
  always_comb begin
    hx_owner.ctx.tile_id = TILE_ID;
    hx_owner.ctx.ctx_slot = 64'(hx_ctx);
    hx_owner.ctx.ctx_generation = {48'd0, nx_owner_ctx_gen};
    hx_owner.task_key = ep_ctx_owner[hx_ctx].task_key;
  end

  scalar_helper_issue #(
    .DESC_COUNT(LC_DESC_SLOTS), .EVENTS(LC_DESC_SLOTS), .OPERANDS(4)
  ) u_helper (
    .clk_i(clk), .rst_ni(rst_n),
    .launch_desc_i(hx_launch_desc), .wait_events_i(hx_wait_events),
    .desc_count_i(hx_desc_count),
`ifdef CN_CU_EXEC_N1
    .instr_valid_i(hx_adp_valid && (!cu_exec_session_i || cu_legacy_pass)), .instr_ready_o(cu_legacy_ready),
    .instr_i(nx_instr), .rs1_operand_i(nx_rs1), .owner_i(hx_owner), .op_seq_i(64'(nx_owner_op_seq)), .rsp_o(cu_legacy_rsp),
`else
    .instr_valid_i(hx_adp_valid), .instr_ready_o(hx_adp_ready),
    .instr_i(nx_instr), .rs1_operand_i(nx_rs1),
    .owner_i(hx_owner), .op_seq_i(64'(nx_owner_op_seq)), .rsp_o(nx_rsp),
`endif
    .arena_generation_i(ep_place_arena_gen[hx_ctx*64 +: 64][31:0]),
    .scope_epoch_i(32'd0),
    .mfe_desc_valid_o(hx_mfe_desc_valid), .mfe_desc_ready_i(hx_mfe_desc_ready),
    .mfe_desc_o(hx_mfe_desc),
    .wait_valid_o(hx_wait_valid), .wait_all_o(hx_wait_all), .wait_ctx_o(hx_wait_ctx),
    .wait_count_o(hx_wait_count), .wait_keys_o(hx_wait_keys),
    .wait_ready_i(hx_wait_ready), .wait_reject_i(hx_wait_reject),
    .wait_direct_ok_i(hx_wait_dok), .wait_direct_fail_i(hx_wait_dfail),
    .wait_park_i(hx_wait_park),
    .phase_valid_o(hx_phase_valid), .phase_owner_o(hx_phase_owner),
    .phase_direction_o(hx_phase_dir), .phase_seq_o(hx_phase_seq),
    .phase_seq_i(64'd0), .phase_ready_i(hx_phase_ready),
    .ret_cmd_valid_o(hx_ret_valid), .ret_cmd_kind_o(hx_ret_kind),
    .ret_cmd_owner_o(hx_ret_owner),
    .ret_exec_drained_o(), .ret_no_old_inflight_o(), .ret_region_ended_o(),
    .ret_local_reclaimed_o(), .ret_w4_closed_o(), .ret_finish_status_o(),
    .ret_drain_evidence_seq_o(), .ret_first_fault_ref_o(),
    .ret_cmd_ready_i(ep_stop_ready), .ret_cmd_reject_i(ep_stop_reject),
    // drain evidence mirrors: the same facts the control endpoint owns for
    // the presenting context (scalar tile: no region engine, so region_ended
    // is architecturally true; local_reclaimed is the W4 closure fact).
    .exec_drained_i(core_backend_drained[hx_ctx]),
    .no_old_inflight_i(!no_old_inflight[hx_ctx]),
    .region_ended_i(1'b1),
    .local_reclaimed_i(1'b1),
    .w4_closed_i(w4_closed[hx_ctx]),
    .drain_evidence_seq_i({59'd0, tile_drain_evidence}),
    .first_fault_ref_i(flt_rec_valid ? flt_rec.code : 64'd0),
`ifdef CN_CU_EXEC_N1
    .fault_o(cu_legacy_fault),.fault_code_o(cu_legacy_fault_code),.fault_abi_o(cu_legacy_fault_abi),
    .fault_csr_o(cu_legacy_fault_csr),.fault_op_seq_o(cu_legacy_fault_opseq),
`else
    .fault_o(hx_fault), .fault_code_o(hx_fault_code), .fault_abi_o(hx_fault_abi),
    .fault_csr_o(hx_fault_csr), .fault_op_seq_o(hx_fault_opseq),
`endif
    .mfe_txn_seq_o()
  );

  // C049 mfe.submit hint: presentation-independent, never owner-indexed.
  // The owner-exact drain belongs to the real handshake only (hx_desc_offer
  // and hx_mfe_desc_ready mask both sides of the actual transfer). The hint
  // must be the raw MFE ingress capacity AND "some Context's drain permits a
  // submit": an owner-indexed hint would oscillate against the grant that
  // selects the owner (grant ctx0 -> ctx0's drain bit low -> helperHold ->
  // no grant -> RR fallback -> ...), the same no-fixed-point the phase probe
  // avoids. mfe_top's desc_ready_o is capacity (alloc slot + binding table),
  // not a function of the presented descriptor.
  logic hx_mfe_hint;
`ifdef CN_VME_NATIVE
`ifdef CN_CU_EXEC_N1
  // In exec mode a held head must re-present even an invalid action while MFE has no credits.
  assign hx_mfe_hint = cu_exec_session_i || (mfe_desc_mux_ready && (|hx_mfe_drain_ok));
`else
  assign hx_mfe_hint = mfe_desc_mux_ready && (|hx_mfe_drain_ok);
`endif
`else
  assign hx_mfe_hint = mfe_hx_ready_raw && (|hx_mfe_drain_ok);
`endif

  // helper ownerReady input of the Core: per-kind readiness probes
  // The probes are scheduling hints for the stalled-carrier re-presentation inside
  // the Core — presentation-independent state, never the valid-gated handshake
  // itself: the handshake can only rise once a carrier is presented, and the probe
  // consumer is exactly what re-presents it (C040e deadlock: hh=1 && or[phase]=0
  // forever with the valid-gated hx_phase_ready wired here). The adapter's real
  // handshake at hx_phase_ready is unchanged and remains the authority on consume.
  assign nx_owner_ready_phys = {
    ep_stop_ready,                     // task.ret: endpoint STOP intake
    |ep_phase_probe,                   // phase.signal: presentation-independent probe;
                                       // any-context-ready is the exact hint for C1 and an
                                       // optimistic hint for C2+ (oscillates, never deadlocks:
                                       // indexing by the presented slot reads garbage precisely
                                       // when nothing is presented — the state the probe is for)
    hx_wait_ready || hx_wait_reject,   // event.wait
    hx_mfe_hint                        // mfe.submit: presentation-independent capacity
  };

  // adapter single-channel STOP/phase outputs -> per-context endpoint inputs.
  // The adapter's owner identity names the context; the endpoint consumes
  // only when the owner matches, so a plain demux by owner slot is exact.
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_hxdemux
`ifdef CN_VME_NATIVE
`ifdef CN_CU_R5_EXEC
    assign hx_phase_valid_perctx[c] = (hx_phase_valid && (hx_phase_owner.ctx.ctx_slot == 64'(c))) ||
                                      (!cu_exec_session_i && mv_phase_valid[c]);
    assign hx_phase_owner_perctx[c] = (!cu_exec_session_i && mv_phase_valid[c]) ? mv_phase_owner[c] : hx_phase_owner;
    assign hx_phase_dir_perctx[c]   = (!cu_exec_session_i && mv_phase_valid[c]) ? mv_phase_dir[c] : hx_phase_dir;
`else
    assign hx_phase_valid_perctx[c] = (hx_phase_valid && (hx_phase_owner.ctx.ctx_slot == 64'(c))) ||
                                      mv_phase_valid[c];
    assign hx_phase_owner_perctx[c] = mv_phase_valid[c] ? mv_phase_owner[c] : hx_phase_owner;
    assign hx_phase_dir_perctx[c]   = mv_phase_valid[c] ? mv_phase_dir[c] : hx_phase_dir;
`endif
`else
    assign hx_phase_valid_perctx[c] = hx_phase_valid && (hx_phase_owner.ctx.ctx_slot == 64'(c));
    assign hx_phase_owner_perctx[c] = hx_phase_owner;
    assign hx_phase_dir_perctx[c]   = hx_phase_dir;
`endif
  end
  assign hx_phase_ready = ep_phase_req_ready[hx_ctx];
  assign hx_phase_seq = 64'd0;

  // ==================================================================
  // mfe engine + local port
  // ==================================================================
  logic         mfe_bind_valid, mfe_bind_ready;
  mfe_binding_t mfe_bind;
  // The endpoint's matched RETIRE releases exactly that Task's mfe_top
  // binding entries: the same 32-bit provenance the Task's descriptors carry
  // (its Context slot and generation, its Arena generation), so an entry is
  // released only by the Task that installed it, after that Task's drain.
  mfe_binding_owner_t mfe_rel;
  always_comb begin
    mfe_rel = '{ctx_slot: ep_retired_slot[31:0],
                ctx_generation: ep_retired_generation[31:0],
                arena_generation: ep_retired_arena[31:0]};
  end
  logic         mfe_term_valid, mfe_term_ready;
  mfe_terminal_t mfe_term;
  logic         mfe_mem_req_valid, mfe_mem_req_ready, mfe_mem_rsp_valid, mfe_mem_rsp_ready;
  mfe_mem_req_t mfe_mem_req;
  mfe_mem_rsp_t mfe_mem_rsp;
  logic         mfe_tack_valid, mfe_tack_ready;
  mfe_term_ack_t mfe_tack;
  logic         mfe_lreq_valid, mfe_lreq_ready, mfe_lrsp_valid, mfe_lrsp_ready;
  mfe_local_req_t mfe_lreq;
  mfe_local_rsp_t mfe_lrsp;
  logic         mfe_poisoned;

  logic [$clog2(MFE_INFLIGHT+1)-1:0] mfe_outstanding;
  logic mfe_inv_err;
  logic mfe_bind_conflict;  // the launch's binding install conflicts with a live owner entry
  logic core_tile_freeze;
  logic core_issue_ctx;
`ifdef CN_VME_NATIVE
  // C049 helper MFE_SUBMIT memory-order interlock, gate BEFORE arbitration.
  // A live helper instruction is never offered to mfe_top while an older
  // memory obligation of its Context is unsettled, and BOTH sides of the
  // one handshake are masked by the same fact (the T11 rule): the adapter
  // sees no ready (so it holds, never consumes) and mfe_top sees no valid
  // (so it cannot accept the same live descriptor early or repeatedly).
  // The offer returns the instant the drain fact holds; the Core's
  // owner-ready hint follows the same bit and re-presents the held carrier.
  logic hx_desc_offer;
  assign hx_desc_offer = hx_mfe_desc_valid && hx_mfe_drain_ok[hx_ctx];
  // One descriptor is SELECTED before any ready is returned. This prevents
  // the downstream mfe_top from firing while both upstream valid sources
  // see ready=0. Fairness toggles on each real descriptor fire.
  logic desc_both, desc_sel;
  assign desc_both = hx_desc_offer && mv_desc_valid;
  assign desc_sel  = desc_both ? desc_arb_q : mv_desc_valid;
`ifdef CN_CU_EXEC_N1
  assign mfe_desc_mux_valid = cu_exec_session_i ? cu_desc_valid : (hx_desc_offer || mv_desc_valid);
  assign mfe_desc_mux = cu_exec_session_i ? cu_desc : (desc_sel ? mv_desc : hx_mfe_desc);
`else
  assign mfe_desc_mux_valid = (hx_desc_offer || mv_desc_valid) &&
                              (desc_sel ? mv_desc_valid : hx_desc_offer);
  assign mfe_desc_mux       = desc_sel ? mv_desc : hx_mfe_desc;
`endif
  assign hx_mfe_desc_ready  = mfe_desc_mux_ready && !desc_sel && hx_mfe_drain_ok[hx_ctx];
`ifdef CN_CU_R5_EXEC
  assign mv_desc_ready      = !cu_exec_session_i && mfe_desc_mux_ready && desc_sel;
`else
  assign mv_desc_ready      = mfe_desc_mux_ready &&  desc_sel;
`endif
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) desc_arb_q <= 1'b0;
    else if (mfe_desc_mux_valid && mfe_desc_mux_ready) desc_arb_q <= ~desc_sel;
  end
`ifdef CN_CU_EXEC_N1
  assign mfe_term_ready = cu_exec_session_i ? cu_term_ready : lc_term_ready && mv_term_ready;
`else
  assign mfe_term_ready = lc_term_ready && mv_term_ready;
`endif
  assign mfe_term_fire_w    = mfe_term_valid && mfe_term_ready;
  assign mv_phase_ready     = ep_phase_req_ready;
`ifdef CN_CU_EXEC_N1
  assign lc_desc_fire = !cu_exec_session_i && mfe_desc_mux_valid && mfe_desc_mux_ready;
`else
  assign lc_desc_fire = mfe_desc_mux_valid && mfe_desc_mux_ready;
`endif
  assign lc_mfe_txn    = mfe_desc_mux.txn_id;
  assign lc_desc_dir_in = (mfe_desc_mux.src_kind == c032_mfe_pkg::KIND_EXT);
  assign lc_mfe_bid    = mfe_desc_mux.binding_id;
  assign lc_mfe_bgen    = mfe_desc_mux.binding_generation;
  assign lc_mfe_boff    = mfe_desc_mux.binding_offset;
  assign lc_mfe_loff    = mfe_desc_mux.local_offset;
  assign lc_mfe_bytes   = mfe_desc_mux.bytes;

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      entry_start_pending_q <= '0;
      entry_start_gated_w   <= '0;
      final_store_visible_q <= '0;
      for (int c = 0; c < CONTEXT_COUNT; c++) final_store_pending_q[c] <= 1'b0;
    end else begin
      entry_start_gated_w <= '0;
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (core_entry_start_valid[c]) begin
          entry_start_pending_q[c] <= 1'b1;
          final_store_visible_q[c] <= 1'b0;
          final_store_pending_q[c] <= 1'b0;
        end
        if (entry_start_pending_q[c] &&
`ifdef CN_CU_EXEC_N1
            (cu_live[c] || cu_legacy_eligible[c])) begin
`else
            (!lc_ctx_native_vme[c] || mv_inputs_ready[c])) begin
`endif
          entry_start_gated_w[c]  <= 1'b1;
          entry_start_pending_q[c] <= 1'b0;
        end
        // STOP is an intent. The output move may start only after that
        // Task's STOP retired, its generation still matches, execution is
        // drained and no vector DBus obligation remains (real store visible).
        if (ep_ctx_accepted[c] && !core_entry_start_valid[c] && core_task_retired[c] &&
            !final_store_pending_q[c] && !final_store_visible_q[c] &&
            (ts_owner_gen_flat[c*16 +: 16] == core_per_ctx_gen[c*16 +: 16]) &&
            !ep_ctx_cancelled[c] && !core_cancel_valid[c])
          final_store_pending_q[c] <= 1'b1;
        if (final_store_pending_q[c] && core_exec_drained[c] &&
            vec_drain[c] && !vec_outstanding[c] &&
            !ep_ctx_cancelled[c] && !core_cancel_valid[c]) begin
          final_store_visible_q[c] <= 1'b1;
          final_store_pending_q[c] <= 1'b0;
        end
        if (core_cancel_valid[c] || ep_ctx_cancelled[c]) begin
          final_store_visible_q[c] <= 1'b0;
          final_store_pending_q[c] <= 1'b0;
`ifdef CN_CU_R5_EXEC
          entry_start_pending_q[c] <= 1'b0;
`endif
        end
      end
    end
  end
`else
   assign mfe_term_ready  = lc_term_ready;
   assign mfe_term_fire_w = mfe_term_valid && mfe_term_ready;
  assign hx_mfe_desc_ready = mfe_hx_ready_raw && hx_mfe_drain_ok[hx_ctx];
   assign lc_desc_fire = hx_mfe_desc_valid && hx_mfe_desc_ready;
  assign lc_mfe_txn    = hx_mfe_desc.txn_id;
  assign lc_desc_dir_in = (hx_mfe_desc.src_kind == c032_mfe_pkg::KIND_EXT);
  assign lc_mfe_bid    = hx_mfe_desc.binding_id;
  assign lc_mfe_bgen    = hx_mfe_desc.binding_generation;
  assign lc_mfe_boff    = hx_mfe_desc.binding_offset;
  assign lc_mfe_loff    = hx_mfe_desc.local_offset;
  assign lc_mfe_bytes   = hx_mfe_desc.bytes;
`endif

  mfe_top #(
    .INFLIGHT(MFE_INFLIGHT), .LOCAL_BYTES(MFE_LOCAL_BYTES), .BINDINGS(MFE_BINDINGS)
  ) u_mfe (
    .clk, .rst_n,
`ifdef CN_VME_NATIVE
    .desc_valid_i(mfe_desc_mux_valid), .desc_ready_o(mfe_desc_mux_ready),
    .desc_i(mfe_desc_mux),
`else
     .desc_valid_i(hx_mfe_desc_valid && hx_mfe_drain_ok[hx_ctx]),
    .desc_ready_o(mfe_hx_ready_raw),
    .desc_i(hx_mfe_desc),
`endif
    .bind_valid_i(mfe_bind_valid), .bind_ready_o(mfe_bind_ready), .bind_i(mfe_bind),
    .rel_valid_i(ep_ctx_retired), .rel_i(mfe_rel),
`ifdef CN_VME_NATIVE
`ifdef CN_CU_EXEC_N1
    .cancel_valid_i(cu_exec_session_i ? cu_cancel_valid : mv_cancel_valid),
    .cancel_txn_i(cu_exec_session_i ? cu_cancel_txn : mv_cancel_txn),
`else
    .cancel_valid_i(mv_cancel_valid), .cancel_txn_i(mv_cancel_txn),
`endif
`else
    .cancel_valid_i(1'b0), .cancel_txn_i(32'd0),
`endif
    .isolation_failed_i(1'b0), .quiescent_reset_i(1'b0), .poisoned_o(mfe_poisoned),
    .term_valid_o(mfe_term_valid), .term_ready_i(mfe_term_ready), .term_o(mfe_term),
    .mem_req_valid_o(mfe_mem_req_valid), .mem_req_ready_i(mfe_mem_req_ready),
    .mem_req_o(mfe_mem_req),
    .mem_rsp_valid_i(mfe_mem_rsp_valid), .mem_rsp_ready_o(mfe_mem_rsp_ready),
    .mem_rsp_i(mfe_mem_rsp),
    .term_ack_valid_o(mfe_tack_valid), .term_ack_ready_i(mfe_tack_ready),
    .term_ack_o(mfe_tack),
    .local_req_valid_o(mfe_lreq_valid), .local_req_ready_i(mfe_lreq_ready),
    .local_req_o(mfe_lreq),
    .local_rsp_valid_i(mfe_lrsp_valid), .local_rsp_ready_o(mfe_lrsp_ready),
    .local_rsp_i(mfe_lrsp),
    .outstanding_o(mfe_outstanding), .sent_o(), .rsps_o(), .acks_o(), .absorbed_o(), .stale_rsp_o(),
    .bind_live_o(), .bind_conflict_o(mfe_bind_conflict), .bind_released_o(), .bind_release_refused_o(),
    .local_sent_o(), .local_rsps_o(), .local_stale_o(), .local_fault_o(), .local_retracted_o(),
    .tracker_terminals_o(), .tracker_stale_cancel_o(), .tracker_refused_o(),
    .err_code_o(), .invariant_error_o(mfe_inv_err)
  );

  logic         place_valid, place_ready, place_reject;
  logic [31:0]  place_ctx;
  mfe_frame_t   place_frame;

  mfe_l1_port #(.CONTEXT_COUNT(CONTEXT_COUNT)) u_mfeport (
    .clk, .rst_n,
    .local_req_valid_i(mfe_lreq_valid), .local_req_ready_o(mfe_lreq_ready),
    .local_req_i(mfe_lreq),
    .local_rsp_valid_o(mfe_lrsp_valid), .local_rsp_ready_i(mfe_lrsp_ready),
    .local_rsp_o(mfe_lrsp),
    .placement_valid_i(place_valid), .placement_ready_o(place_ready),
    .placement_reject_o(place_reject),
    .placement_context_i(place_ctx), .placement_i(place_frame),
    .spm_req_o(spm_req), .spm_rsp_i(spm_rsp),
    .accepted_o(), .terminal_o(), .fault_o(), .stale_o(), .invariant_error_o()
  );

  // ==================================================================
  // memory bridge
  // ==================================================================
  logic        mb_t2g_valid, mb_t2g_ready;
  logic [4:0]  mb_t2g_words;
  logic [1087:0] mb_t2g_frame;

  mem_bridge #(.TILE_ID(TILE_ID)) u_mem_bridge (
    .clk, .rst_n,
    .g2t_valid_i(g2t_valid[3]), .g2t_ready_o(g2t_ready[3]),
    .g2t_words_i(cw(g2t_words_flat, 3)), .g2t_frame_i(cf(g2t_frame_flat, 3)),
    .t2g_valid_o(mb_t2g_valid), .t2g_ready_i(mb_t2g_ready),
    .t2g_words_o(mb_t2g_words), .t2g_frame_o(mb_t2g_frame),
    .mfe_req_valid_i(mfe_mem_req_valid && fc_gate_open), .mfe_req_ready_o(mfe_mem_req_ready),
    .mfe_req_i(mfe_mem_req),
    .mfe_rsp_valid_o(mfe_mem_rsp_valid), .mfe_rsp_ready_i(mfe_mem_rsp_ready),
    .mfe_rsp_o(mfe_mem_rsp),
    .mfe_term_valid_i(mfe_tack_valid), .mfe_term_ready_o(mfe_tack_ready),
    .mfe_term_i(mfe_tack),
    .cp_req_valid_i(cp_mem_req_valid && fc_gate_open), .cp_req_ready_o(cp_mem_req_ready),
    .cp_req_i(cp_mem_req),
    .cp_rsp_valid_o(cp_mem_rsp_valid), .cp_rsp_ready_i(cp_mem_rsp_ready),
    .cp_rsp_o(cp_mem_rsp),
    .cp_term_valid_i(cp_term_valid), .cp_term_ready_o(cp_term_ready),
    .cp_term_i(cp_term),
    .fault_pulse_o(mb_fault_pulse), .fault_code_o(mb_fault_code),
    // observability counters are consumed at the C040e evidence boundary
    // upstream of this tile; they are intentionally open here, never tied.
`ifdef CN_CU_V4_EXEC
    .stale_rsp_o(mb_stale_rsp_w), .sent_o(), .rsps_o(),
`else
    .stale_rsp_o(), .sent_o(), .rsps_o(),
`endif
    .invariant_error_o(mb_inv_err)
  );
  logic mb_fault_pulse;
  logic [63:0] mb_fault_code;
  logic mb_inv_err;
  assign t2g_valid[3] = mb_t2g_valid;
  assign t2g_words_flat[15 +: 5] = mb_t2g_words;
  assign t2g_frame_flat[3264 +: 1088] = mb_t2g_frame;
  assign mb_t2g_ready = t2g_ready[3];

  // DEBUG channel: consumed, counted unsupported; no output ever.
  assign g2t_ready[4] = 1'b1;
  assign t2g_valid[4] = 1'b0;
  assign t2g_words_flat[20 +: 5] = '0;
  assign t2g_frame_flat[4352 +: 1088] = '0;

  // ==================================================================
  // event table
  // ==================================================================
  logic         ev_alloc_valid, ev_alloc_ready, ev_alloc_reject;
  event_key_t   ev_alloc_key;
  logic [1:0]   ev_alloc_kind;
  word_t        ev_alloc_producer, ev_alloc_future;
  c033_event_pkg::completion_t  lc_comp;
  logic         lc_comp_valid, lc_comp_ready;
  logic [CONTEXT_COUNT-1:0] ev_armed, ev_wake_ok, ev_wake_fail;

`ifdef CN_VME_NATIVE
  localparam int unsigned EV_SOURCES = 3;
`else
  localparam int unsigned EV_SOURCES = 2;
`endif
  c033_event_pkg::completion_t [EV_SOURCES-1:0] ev_comp;
  logic [EV_SOURCES-1:0] ev_comp_valid, ev_comp_ready;
  c033_event_pkg::completion_t region_comp;
  logic region_comp_valid, region_comp_ready;

  always_comb begin
    ev_comp_valid = '0;
    ev_comp = '{default: '0};
    ev_comp[0] = lc_comp;
    ev_comp[1] = fc_notify_comp;
    ev_comp_valid[0] = lc_comp_valid;
    ev_comp_valid[1] = fc_notify_valid;
    lc_comp_ready = ev_comp_ready[0];
`ifdef CN_CU_EXEC_N1
    if(cu_exec_session_i) begin ev_comp[0]=cu_comp;ev_comp_valid[0]=cu_comp_valid;lc_comp_ready=0;end
`endif
    fc_notify_ready = ev_comp_ready[1];
`ifdef CN_VME_NATIVE
    ev_comp[2] = region_comp;
    ev_comp_valid[2] = region_comp_valid;
    region_comp_ready = ev_comp_ready[2];
`endif
  end

  event_table #(
    .CONTEXT_COUNT(CONTEXT_COUNT),
`ifdef CN_CU_EXEC_N1
    .FRONTIER(32),
`else
    .FRONTIER(16),
`endif
    .OPERANDS(4),
    .SOURCES(EV_SOURCES), .COUNTER_BITS(32), .TILE_ID(TILE_ID)
  ) u_events (
    .clk_i(clk), .rst_ni(rst_n),
`ifdef CN_CU_EXEC_N1
    .cu_alloc_can_o(cu_alloc_can),.cu_cancel_i(cu_fail_stop & {CONTEXT_COUNT{cu_exec_session_i}}),.cu_cancel_ctx_i(cu_cancel_ctx),
    .cu_comp_stored_o(cu_comp_stored),
    .cu_comp_refused_o(cu_comp_refused),.cu_comp_collision_o(cu_comp_collision),.cu_live_events_o(cu_w6_live),
`ifdef CN_CU_V4_EXEC
    .wire_comp_refused_o(ev_wire_comp_refused),
`endif
    .alloc_valid_i(cu_exec_session_i ? cu_alloc_valid : ev_alloc_valid),
    .alloc_key_i(cu_exec_session_i ? cu_alloc_key : ev_alloc_key),
    .alloc_kind_i(cu_exec_session_i ? cu_alloc_kind : ev_alloc_kind),
    .alloc_producer_i(cu_exec_session_i ? CU_ACTION_PRODUCER : ev_alloc_producer),
    .alloc_future_i(cu_exec_session_i ? 64'd1 : ev_alloc_future),
`else
    .alloc_valid_i(ev_alloc_valid), .alloc_key_i(ev_alloc_key),
    .alloc_kind_i(ev_alloc_kind), .alloc_producer_i(ev_alloc_producer),
    .alloc_future_i(ev_alloc_future),
`endif
    .alloc_ready_o(ev_alloc_ready), .alloc_reject_o(ev_alloc_reject),
    .comp_valid_i(ev_comp_valid), .comp_i(ev_comp), .comp_ready_o(ev_comp_ready),
`ifdef CN_VME_NATIVE
`ifdef CN_CU_EXEC_N1
    .wait_valid_i(cu_exec_session_i ? cu_wait_valid : (reg_wait_valid || hx_wait_valid)),
    .wait_all_i(!cu_exec_session_i && (reg_wait_valid ? reg_wait_all : hx_wait_all)),
    .wait_ctx_i(cu_exec_session_i ? ep_ctx_owner[hx_ctx].ctx : (reg_wait_valid ? reg_wait_ctx : hx_wait_ctx)),
    .wait_count_i(cu_exec_session_i ? 64'd1 : (reg_wait_valid ? reg_wait_count : hx_wait_count)),
    .wait_keys_i(cu_exec_session_i ? {{3*$bits(event_key_t){1'b0}},cu_wait_key} : (reg_wait_valid ? reg_wait_keys : hx_wait_keys)),
`else
    .wait_valid_i(reg_wait_valid ? reg_wait_valid : hx_wait_valid),
    .wait_all_i(reg_wait_valid ? reg_wait_all : hx_wait_all),
    .wait_ctx_i(reg_wait_valid ? reg_wait_ctx : hx_wait_ctx),
    .wait_count_i(reg_wait_valid ? reg_wait_count : hx_wait_count),
    .wait_keys_i(reg_wait_valid ? reg_wait_keys : hx_wait_keys),
`endif
    .wait_ready_o(ev_wait_ready), .wait_reject_o(ev_wait_reject),
    .direct_ok_o(ev_wait_dok), .direct_fail_o(ev_wait_dfail), .park_o(ev_wait_park),
`else
    .wait_valid_i(hx_wait_valid), .wait_all_i(hx_wait_all), .wait_ctx_i(hx_wait_ctx),
    .wait_count_i(hx_wait_count), .wait_keys_i(hx_wait_keys),
    .wait_ready_o(hx_wait_ready), .wait_reject_o(hx_wait_reject),
    .direct_ok_o(hx_wait_dok), .direct_fail_o(hx_wait_dfail), .park_o(hx_wait_park),
`endif
    .armed_o(ev_armed), .wake_ok_o(ev_wake_ok), .wake_fail_o(ev_wake_fail),
    .fault_valid_i(ev_fault_valid), .fault_ctx_i(ev_fault_ctx),
    .query_key_i('0), .query_o(),
    .counts_o(ev_counts), .counts_seen_o(ev_counts_seen),
    .mark_events_i(ep_mark_events), .mark_count_o(ev_mark_count),
    .abandon_events_i(ep_abandon_events), .abandon_ready_o(ev_abandon_ready),
    .live_events_o(ev_live_events)
  );

`ifdef CN_VME_NATIVE
  assign hx_wait_ready  = !reg_wait_valid && ev_wait_ready;
  assign hx_wait_reject = !reg_wait_valid && ev_wait_reject;
  assign hx_wait_dok    = !reg_wait_valid && ev_wait_dok;
  assign hx_wait_dfail  = !reg_wait_valid && ev_wait_dfail;
  assign hx_wait_park   = !reg_wait_valid && ev_wait_park;
  assign reg_wait_ready  = reg_wait_valid && ev_wait_ready;
  assign reg_wait_reject = reg_wait_valid && ev_wait_reject;
`endif

  // ---- event table lifecycle wiring (C034 reset segment + fault voiding) ----
  // MARK/abandon are the reset endpoint's sole authority; the table's count
  // and readiness facts feed the endpoint back. counts/live projections are
  // live wires consumed by the drain evidence and the top observability.
  logic                       ep_mark_events, ep_abandon_events;
  c033_event_pkg::word_t      ev_mark_count, ev_live_events;
  logic                       ev_abandon_ready;
  counts_t [CONTEXT_COUNT-1:0]        ev_counts;
  counter_flags_t [CONTEXT_COUNT-1:0] ev_counts_seen;
  // Fault voiding: a completion landing in the table with an error or timeout
  // terminal status is the task/engine-fault fact the C015 rule voids armed
  // wait records on. The completion context identity is the routing target;
  // tile-local events carry this tile's id by construction.
  logic                              ev_fault_valid;
  context_key_t                      ev_fault_ctx;
  // The void pulse must reach armed records of EVERY operand key the faulted
  // context waits on — including keys allocated under peer/shared ownership
  // — so the context identity is the faulting task's physical slot, not the
  // completing record's key context. ev_comp[0] is the launch completion
  // (task_private by construction); forward-consumer notifications carry
  // their own routed context.
  logic        ev_fault_valid_q;
  context_key_t ev_fault_ctx_q;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      ev_fault_valid_q <= 1'b0;
      ev_fault_ctx_q   <= '0;
    end else begin
      ev_fault_valid_q <= 1'b0;
`ifdef CN_CU_EXEC_N1
      if ((cu_exec_session_i ? cu_comp_stored : ev_comp_ready[0]) && ev_comp_valid[0] &&
`else
      if (ev_comp_valid[0] && ev_comp_ready[0] &&
`endif
          ((ev_comp[0].status == EV_ERROR) || (ev_comp[0].status == EV_TIMEOUT))) begin
        ev_fault_valid_q <= 1'b1;
        ev_fault_ctx_q   <= ev_comp[0].key.ctx;
      end
    end
  end
  assign ev_fault_valid = ev_fault_valid_q;
  assign ev_fault_ctx   = ev_fault_ctx_q;

  // ==================================================================
  // launch control
  // ==================================================================
  logic         lc_place_valid, lc_place_ready, lc_place_reject;
  logic [31:0]  lc_place_ctx;
  mfe_frame_t   lc_place_frame;
  logic         lc_bind_valid, lc_bind_ready;
  mfe_binding_t lc_bind;
  logic         lc_alloc_valid, lc_alloc_ready, lc_alloc_reject;
  event_key_t   lc_alloc_key;
  logic [1:0]   lc_alloc_kind;
  word_t        lc_alloc_producer, lc_alloc_future;
  logic         lc_exec_inc, lc_exec_dec;
  logic [7:0]   lc_exec_prog;
  logic [INSTALL_EPOCH_BITS-1:0] lc_exec_epoch;
  logic [CONTEXT_COUNT*16-1:0] lc_gen_flat;
  logic         lc_inv_err;

  // MFE terminal consumption is exclusive to the launch completion path:
  // mfe_term_ready is asserted only when the completion buffer can accept.
  logic         lc_term_ready;

  // C048 native launch identity / install gate. In the scalar build these are
  // held at zero, so launch_ctl behavior is unchanged. In the CN_VME_NATIVE
  // build native_mode is the build's own capability fact — DRIVEN, never
  // left floating — so the launch gate is live: a Task whose trusted setup
  // was attach-authenticated as VME (setup_vme_required_i) never launches
  // until that same resolved slot's policy is active with class is_vme AND
  // its sealed range table is active; an attach/policy class contradiction
  // fails closed at the gate as a launch-setup invariant.
  logic                              native_mode;
  logic [PROG_SLOTS-1:0]             vme_policy_active_w, vme_range_active_w, vme_slot_is_vme_w;
  logic [PROG_SLOTS-1:0]             vme_slot_policy_missing_w;
  logic                              setup_vme_required;
   logic [CONTEXT_COUNT-1:0]          lc_ctx_program_valid, lc_ctx_native_vme;
  logic [CONTEXT_COUNT-1:0]          lc_ctx_native_class;
  logic [CONTEXT_COUNT-1:0]          lc_ctx_slot_valid, lc_native_launch_held, lc_setup_ready;
  logic [CONTEXT_COUNT*64-1:0]       lc_ctx_program_id, lc_ctx_program_version;
  logic [CONTEXT_COUNT*32-1:0]       lc_ctx_program_epoch;
  logic [CONTEXT_COUNT*64-1:0]       lc_ctx_program_slot, lc_ctx_program_text_base;
  logic [CONTEXT_COUNT-1:0][PROG_SLOT_W-1:0] lc_ctx_slot;
`ifndef CN_VME_NATIVE
  assign native_mode = 1'b0;
  assign vme_policy_active_w = '0;
  assign vme_range_active_w  = '0;
  assign vme_slot_is_vme_w   = '0;
  assign vme_slot_policy_missing_w = '0;
  assign setup_vme_required  = 1'b0;
`endif
`ifdef CN_VME_NATIVE
  // the build's own capability fact: this Tile HAS the native VME engine, so
  // launch_ctl's gate is live. The attach fact is the host's authenticated
  // class statement carried on the trusted setup beat.
  assign native_mode = 1'b1;
  assign setup_vme_required = setup_vme_required_i;
`endif
  launch_ctl #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .DESC_SLOTS(LC_DESC_SLOTS), .EP_DESC_SLOTS(EP_DESC_SLOTS),
    .WINDOW_COUNT(NSLOTS), .PROG_SLOTS(PROG_SLOTS), .SETUP_SLOTS(8),
    .SLOT_BYTES(SLOT_BYTES), .TILE_ID(TILE_ID)
  ) u_launch (
    .clk, .rst_n,
`ifdef CN_CU_EXEC_N1
    .cu_exec_session_i,.cu_policy_active_i(cu_active_cam),.cu_frame_bytes_i(cu_frame_bytes),
    .cu_reuse_ok_i(cu_reuse_ok),
    .cu_bindings_i(cu_binding_counts),.ep_desc_count_i(ep_launch_count),
`ifdef CN_CU_V4_EXEC
    .reset_invalidate_i(ep_invalidate_fire),.reset_inv_slot_i(is_reset_inv_slot),
`endif
`endif
    .core_backend_drained_i(core_backend_drained),
    .core_ctx_generation_flat_i(core_per_ctx_gen),
    .ep_ctx_accepted_i(ep_ctx_accepted), .ep_ctx_cancelled_i(ep_ctx_cancelled),
    .ep_launch_closed_i(ep_launch_closed), .ep_ctx_owner_i(ep_ctx_owner),
    .ep_launch_desc_flat_i(ep_launch_desc_flat),
    .ep_launch_program_flat_i(ep_launch_program_flat),
    .ep_place_valid_i(ep_place_valid),
    .ep_place_ctx_generation_i(ep_place_ctx_gen),
    .ep_place_arena_generation_i(ep_place_arena_gen),
    .ep_place_bank_base_i(ep_place_bank_base), .ep_place_bank_bytes_i(ep_place_bank_bytes),
    .ep_place_reserved_bytes_i(ep_place_reserved), .ep_place_stripe_bytes_i(ep_place_stripe),
    .is_ready_i(is_ready), .is_slot_valid_i(is_slot_valid),
    .ident_valid_i(ident_valid), .ident_pid_i(ident_pid), .ident_ver_i(ident_ver),
    .ident_hash_i(ident_hash), .ident_epoch_i(ident_epoch), .ident_addr_i(ident_addr),
    .setup_valid_i(setup_valid_i), .setup_ready_i(setup_ready_o),
    .setup_program_id_i(setup_program_id_i64), .setup_version_i(setup_version_i64),
    .setup_package_hash_i(setup_package_hash_i256),
    .setup_program_epoch_i(setup_program_epoch_i64), .setup_slot_i(setup_slot_i64),
    .setup_entry_pc_i(setup_entry_pc_i64), .setup_text_base_i(setup_text_base_i64),
    .setup_vme_required_i(setup_vme_required),
    .ctx_accepted_o(core_ctx_accepted), .program_ready_o(core_program_ready),
    .launch_a0_valid_o(core_launch_a0_valid), .launch_a0_o(core_launch_a0_data),
    .entry_start_valid_o(core_entry_start_valid), .entry_start_pc_o(core_entry_pc),
    .pending_launch_o(lc_pending_launch), .advance_gen_o(core_advance_gen), .core_generation_flat_o(lc_gen_flat),
    .native_mode_i(native_mode), .slot_policy_active_i(vme_policy_active_w),
    .slot_range_active_i(vme_range_active_w), .slot_is_vme_i(vme_slot_is_vme_w),
    .ctx_program_valid_o(lc_ctx_program_valid),
    .ctx_program_id_o(lc_ctx_program_id),
    .ctx_program_version_o(lc_ctx_program_version),
    .ctx_program_epoch_o(lc_ctx_program_epoch),
    .ctx_program_slot_o(lc_ctx_program_slot),
    .ctx_program_text_base_o(lc_ctx_program_text_base),
     .ctx_native_vme_o(lc_ctx_native_vme),
    .ctx_native_class_o(lc_ctx_native_class),
    .ctx_slot_valid_o(lc_ctx_slot_valid), .ctx_slot_o(lc_ctx_slot),
    .native_launch_held_o(lc_native_launch_held),
    .launch_setup_ready_o(lc_setup_ready),
    .exec_ref_inc_o(lc_exec_inc), .exec_ref_dec_o(lc_exec_dec),
    .exec_ref_prog_id_o(lc_exec_prog), .exec_ref_epoch_o(lc_exec_epoch),
    .placement_valid_o(lc_place_valid), .placement_ready_i(lc_place_ready),
    .placement_reject_i(lc_place_reject),
    .placement_context_o(lc_place_ctx), .placement_o(lc_place_frame),
    .bind_valid_o(lc_bind_valid), .bind_ready_i(lc_bind_ready), .bind_o(lc_bind),
    .win_valid_o(lsu_cfg_valid), .win_ready_i(lsu_cfg_ready),
    .win_reject_i(lsu_cfg_reject),
    .win_context_o(lsu_cfg_ctx), .win_generation_o(lsu_cfg_gen),
    .win_windows_o(lsu_windows),
    .alloc_valid_o(lc_alloc_valid), .alloc_ready_i(lc_alloc_ready),
    .alloc_reject_i(lc_alloc_reject),
    .alloc_key_o(lc_alloc_key), .alloc_kind_o(lc_alloc_kind),
    .alloc_producer_o(lc_alloc_producer), .alloc_future_o(lc_alloc_future),
    .desc_dir_in_o(lc_desc_dir), .desc_binding_id_o(lc_desc_bid),
    .desc_binding_gen_o(lc_desc_bgen), .desc_binding_off_o(lc_desc_boff),
    .desc_local_off_o(lc_desc_loff), .desc_bytes_o(lc_desc_bytes),
    .wait_events_o(lc_wait_events),
`ifdef CN_CU_EXEC_N1
    .mfe_term_valid_i(!cu_exec_session_i && mfe_term_valid),.mfe_term_ready_i(!cu_exec_session_i && mfe_term_valid && lc_term_ready),
`else
    .mfe_term_valid_i(mfe_term_valid), .mfe_term_ready_i(mfe_term_valid && lc_term_ready),
`endif
    .mfe_term_txn_i(mfe_term.txn_id),
    .mfe_desc_fire_i(lc_desc_fire),
    .mfe_desc_txn_i(lc_mfe_txn),
    .mfe_desc_dir_in_i(lc_desc_dir_in),
    .mfe_desc_binding_id_i(lc_mfe_bid),
    .mfe_desc_binding_generation_i(lc_mfe_bgen),
    .mfe_desc_binding_offset_i(lc_mfe_boff),
    .mfe_desc_local_offset_i(lc_mfe_loff),
    .mfe_desc_bytes_i(lc_mfe_bytes),
    .comp_valid_o(lc_comp_valid), .comp_ready_i(lc_comp_ready), .comp_o(lc_comp),
    .mfe_term_final_i(mfe_term.final_state), .mfe_term_err_i(mfe_term.error),
    .invariant_error_o(lc_inv_err), .launch_count_o()
  );

`ifdef CN_VME_NATIVE
  // ==================================================================
  // C048 VME engine: policy/declaration, range classification, lease,
  // per-op settle, task flags, reliable region events and alloc arbitration.
  // ==================================================================
  always_comb begin
    task_end_valid_w = '0;
    task_end_ok_w    = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      // The endpoint retirement carries its own slot+generation; a
      // scalar ep_ctx_retired must never widen to Context 0 only.
      if (ep_ctx_retired && (ep_retired_slot == 64'(c)) &&
          (ep_retired_generation[15:0] == core_per_ctx_gen[c*16 +: 16]))
        task_end_valid_w[c] = 1'b1;
      task_end_ok_w[c] = task_end_valid_w[c] && !ep_ctx_cancelled[c];
    end
  end

  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      for (int l = 0; l < RETIRE_LANES; l++) begin
        automatic int s;
        automatic logic [31:0] inst;
        s = c*RETIRE_LANES + l;
        rv_ret_valid[s] = rt_owner_valid[s] && rt_dbg_valid[s] && !rt_dbg_trap[s];
        rv_ret_ctx[s]   = CTX_AW'(c);
        rv_ret_gen[s]   = rt_owner_gen[s*16 +: 16];
        rv_ret_seq[s]   = rt_owner_seq[s*32 +: 32];
        inst = rt_dbg_inst[s*32 +: 32];
        // Architectural retirement carries the whole instruction; unlike
        // RVVInstruction.bits, its field indices include the seven-bit opcode.
        // vtmv.v.t: funct6=010000, vm=1, vs2=11111, funct3=110, OP-V.
        rv_ret_vtmv[s] = inst[31:20] == 12'h43f && inst[14:12] == 3'b110 &&
                         inst[6:0] == 7'h57;
      end
    end
  end

  vme_native_engine #(
    .SLOTS(PROG_SLOTS), .SETUP_SLOTS(8), .CONTEXT_COUNT(CONTEXT_COUNT),
    .N(VME_N), .RVV_LANES(VME_N), .VME_LANES(VME_N),
    .RV_RETIRE_LANES(RV_RET_LANES),
    .SLOT_BYTES(SLOT_BYTES), .MAX_RANGES(8), .TAG_W(64), .GEN_W(16),
    .CTX_BITS(CTX_AW), .SLOT_W(PROG_SLOT_W), .TILE_ID(TILE_ID),
    .PRODUCER_ID(64'd3)
  ) u_vme_engine (
    .clk_i(clk), .rst_ni(rst_n),
`ifdef CN_CU_EXEC_N1
    .cu_exec_session_i,.cu_live_i(cu_live),.cu_chain_i(cu_chain_active),
    .cu_engine_closed_o(cu_engine_closed),.cu_instances_o32(cu_hw_instances_o32),
`ifdef CN_CU_R5_EXEC
    .cu_r5_reject_i(cu_r5_reject),
`endif
`ifdef CN_CU_MULTI
    .cu_route_i(cu_phy_route),.cu_reject_i(cu_route_reject),.cu_instances_i(cu_instance_count),
    .cu_fault_i(cu_phy_fault || cu_fill_fault || |cu_intervene),
    .cu_late_delta_o(cu_late_delta),.cu_matrix_count_o(cu_matrix_count),
    .cu_isolate_fire_o(cu_isolate_fire),.cu_isolate_tag_o(cu_isolate_tag),
    .cu_isolated_i(cu_owner_idle & cu_operands_closed & core_backend_drained & cu_late_closed),
    .cu_commit_i(cu_phy_commit_valid),.cu_commit_tag_i(cu_phy_commit_tag),
    .cu_flag_valid_i(cu_phy_flag_valid),.cu_flag_tag_i(cu_phy_flag_tag),.cu_flag_bits_i(cu_phy_flag_bits),
`else
`ifdef CN_CU_V4_EXEC
    .cu_v4_n1_isolated_i(cu_owner_idle & cu_operands_closed & core_backend_drained & cu_late_closed),
    .cu_v4_n1_fault_i(cu_exec_session_i && (cu_v4_n1_fault || cu_fill_fault || (|cu_reply.fault))),
    .cu_late_delta_o(cu_late_delta),.cu_matrix_count_o(cu_matrix_count),
    .cu_isolate_fire_o(cu_isolate_fire),.cu_isolate_tag_o(cu_isolate_tag),
`endif
`endif
`ifdef CN_CU_V4_EXEC
    .cu_v4_e2_txn_i(cu_v4_e2_txn),
    .cu_v4_query_txn_i(cu_v4_end_query_txn),
    .cu_v4_chain_settled_o(cu_v4_chain_settled),
`endif
`endif
    .policy_load_valid_i(policy_load_valid_i),
    .policy_load_ready_o(policy_load_ready_o),
    .load_program_id_i(load_program_id_i), .load_version_i(load_version_i),
    .load_package_hash_i(load_package_hash_i),
    .load_program_epoch_i(load_program_epoch_i),
    .load_slot_addr_i(load_slot_addr_i), .policy_load_word_i(policy_load_word_i),
    .range_load_valid_i(range_load_valid_i), .range_load_ready_o(range_load_ready_o),
    .range_load_program_id_i(range_load_program_id_i),
    .range_load_version_i(range_load_version_i),
    .range_load_package_hash_i(range_load_package_hash_i),
    .range_load_program_epoch_i(range_load_program_epoch_i),
    .range_load_slot_addr_i(range_load_slot_addr_i),
    .range_load_count_i(range_load_count_i),
    .range_begin_i(range_begin_i), .range_end_i(range_end_i),
    .range_first_i(range_first_i), .range_last_i(range_last_i),
    .is_resident_i(is_resident), .is_ready_i(is_ready),
    .is_slot_valid_i(is_slot_valid),
    .slot_ident_valid_i(ident_valid),
    .slot_ident_pid_i(ident_pid), .slot_ident_ver_i(ident_ver),
    .slot_ident_hash_i(ident_hash), .slot_ident_epoch_i(ident_epoch),
    .slot_ident_addr_i(ident_addr),
    .slot_text_base_i(vme_slot_text_base), .slot_text_len_i(vme_slot_text_len),
    .ctx_slot_valid_i(lc_ctx_slot_valid), .ctx_slot_i(lc_ctx_slot),
    .ctx_gen_i(core_per_ctx_gen), .ctx_advance_gen_i(core_advance_gen),
    .entry_program_id_i(lc_ctx_program_id),
    .entry_program_version_i(lc_ctx_program_version),
    .entry_program_epoch_i(lc_ctx_program_epoch),
    .entry_slot_addr_i(lc_ctx_program_slot),
    .e1_mode_snapshot_i(e1_snap64),
    .policy_active_o(vme_policy_active_w), .slot_is_vme_o(vme_slot_is_vme_w),
    .range_active_o(vme_range_active_w),
    .policy_fault_o(), .slot_policy_missing_o(vme_slot_policy_missing_w), .range_fault_o(),
    .range_fault_code_o(),
    .e1_req_valid_i(vme_e1_req), .e1_head_op_seq_i(vme_e1_head_seq),
    .e1_redirect_i(vme_e1_redirect),
    .e1_allow_o(vme_e1_allow), .e1_park_o(vme_e1_parked),
    .e1_region_parked_o(),
    .e2_accept_valid_i(vme_e2_valid), .e2_accept_ctx_i(vme_e2_ctx),
    .e2_accept_is_tile_i(vme_e2_is_tile),
    .e2_accept_tag_i(vme_e2_tag_flat),
    .e2_accept_op_class_i(vme_e2_op_class),
    .mc_inst_valid_i(vs_valid), .mc_op_class_i(vs_op_class),
    .mc_ctx_i(vs_ctx), .mc_tile_idx_i(vs_tile_idx),
    .mc_seed_kind_i(vs_seed_kind), .mc_frm_i(vs_frm),
    .mc_clamp_viol_i(vs_clamp), .mc_mset_is_tn_i(vs_is_tn),
    .mc_prev_vl_nz_i(vs_prev_vl_nz), .mc_settle_fire_i(vs_fire),
    .mc_vtype_i(vs_vtype), .mc_mtype_i(vs_mtype),
    .mc_pc_i(vs_pc), .mc_ctx_gen_i(vs_ctx_gen),
    .settle_tag_i(vs_robtag),
    .mode_policy_reject_o(vme_mode_reject),
    .decl_valid_i(decl_valid), .decl_kind_i(decl_kind),
    .decl_chain_i(decl_chain),
    .decl_ready_o(),
    .rvv_fl_valid_i(rvv_fl_valid), .rvv_fl_tag_i(rvv_fl_tag_flat),
    .rvv_fl_ctx_i(rvv_fl_owner),
    .rvv_fl_fflags_i(rvv_fl_fflags), .rvv_fl_vxsat_i(rvv_fl_vxsat),
    .vme_fl_valid_i(zvt_fl_valid), .vme_fl_ctx_i(zvt_fl_owner),
    .vme_fl_tag_i(zvt_fl_tag_flat),
    .vme_fl_fflags_i(zvt_fl_fflags),
    .vme_commit_valid_i(zvt_vme_rt_valid),
    .vme_commit_tag_i(zvt_vme_rt_tag),
    .rvv_retire_valid_i(rv_ret_valid), .rvv_retire_ctx_i(rv_ret_ctx),
    .rvv_retire_gen_i(rv_ret_gen), .rvv_retire_op_seq_i(rv_ret_seq),
    .rvv_retire_is_vtmv_i(rv_ret_vtmv),
    .task_begin_valid_i(core_entry_start_valid),
    .task_end_valid_i(task_end_valid_w),
    .task_end_ok_i(task_end_ok_w),
    .ctx_cancel_i(core_cancel_valid), .ctx_reset_i(core_advance_gen),
    .ctx_task_exit_i(core_task_retired),
    // Region-local reclaim, NOT the task-retirement chain: STOP retirement
    // waits on region_done, so state_free must not wait on exec_drained.
`ifdef CN_CU_MULTI
    .engine_idle_i(w4_closed & cu_owner_idle),
`else
    .engine_idle_i(w4_closed & {CONTEXT_COUNT{!zvt_busy}}),
`endif
    .vec_drain_i(vec_drain), .mfe_quiescent_i(mfe_outstanding == '0),
    .launch_alloc_valid_i(lc_alloc_valid), .launch_alloc_ready_o(lc_alloc_ready),
    .launch_alloc_reject_o(lc_alloc_reject),
    .launch_alloc_key_i(lc_alloc_key), .launch_alloc_kind_i(lc_alloc_kind),
    .launch_alloc_producer_i(lc_alloc_producer),
    .launch_alloc_future_i(lc_alloc_future),
    .alloc_valid_o(ev_alloc_valid), .alloc_ready_i(ev_alloc_ready),
    .alloc_reject_i(ev_alloc_reject), .alloc_key_o(ev_alloc_key),
    .alloc_kind_o(ev_alloc_kind), .alloc_producer_o(ev_alloc_producer),
    .alloc_future_o(ev_alloc_future),
    .alloc_ack_side_o(), .alloc_reject_side_o(),
    .region_comp_valid_o(region_comp_valid), .region_comp_ready_i(region_comp_ready),
    .region_comp_o(region_comp),
    .region_wait_valid_o(reg_wait_valid), .region_wait_ctx_o(reg_wait_ctx),
    .region_wait_all_o(reg_wait_all), .region_wait_count_o(reg_wait_count),
    .region_wait_keys_o(reg_wait_keys),
    .region_wait_ready_i(reg_wait_ready), .region_wait_reject_i(reg_wait_reject),
    .region_wait_fault_o(),
    .snap_valid_o(sn_valid), .snap_ok_o(sn_ok),
    .snap_vme_valid_o(sn_vme_valid), .snap_ctx_gen_o(sn_gen),
    .snap_program_id_o(sn_pid), .snap_program_version_o(sn_ver),
    .snap_program_epoch_o(sn_epoch), .snap_slot_addr_o(sn_slot),
    .snap_rvv_fflags_o(sn_rvv), .snap_rvv_vxsat_o(sn_xs),
    .snap_vme_fflags_o(sn_vme),
    .lease_phase_o(native_lease_phase),
    .lease_fault_valid_o(native_lease_fault_valid),
    .lease_fault_code_o(native_lease_fault_code),
    .df_fault_pulse_o(native_df_fault_pulse),
    .df_failed_o(native_df_failed),
    .df_fault_code_o(native_df_fault_code),
    .df_fault_group_o(native_df_fault_group),
    .df_fault_op_seq_o(native_df_fault_op_seq),
    .region_busy_o(native_region_busy), .region_ended_o(native_region_ended),
    .obligations_closed_o(),
    .fault_o(native_engine_fault), .fault_code_o(native_engine_fault_code)
  );
  assign vme_policy_active_o = vme_policy_active_w;
  assign vme_range_active_o  = vme_range_active_w;

  // vme_flags_window already latches both ledgers and the installed identity per
  // Context until THAT Context's next entry. Export its valid rising edge instead
  // of merging independent completions into a single first-winner register.
  logic [CONTEXT_COUNT-1:0] sn_valid_q, task_vme_class_q;
  // TaskKey captured at the accepted entry edge, same generation as the
  // flags window. The endpoint owner may be released by the time the
  // snapshot closes, so the snapshot NEVER reads live ep_ctx_owner.
  logic [CONTEXT_COUNT-1:0] saved_owner_valid;
  logic [CONTEXT_COUNT-1:0][15:0] saved_owner_gen;
  logic [CONTEXT_COUNT-1:0][63:0] saved_lg, saved_rlg, saved_do, saved_tid, saved_ch;
`ifdef CN_CU_EXEC_N1
  logic [CONTEXT_COUNT-1:0][63:0] saved_exec_epoch;
`endif
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      task_flags_collision_o <= 1'b0;
      sn_valid_q <= '0;
      task_vme_class_q <= '0;
`ifdef CN_CU_EXEC_N1
      saved_exec_epoch <= '0;
`endif
      saved_owner_valid <= '0; saved_owner_gen <= '0;
      saved_lg <= '0; saved_rlg <= '0; saved_do <= '0; saved_tid <= '0; saved_ch <= '0;
    end else begin
      sn_valid_q <= sn_valid;
      // A second successful close of an already closed native window is still
      // a protocol error. Simultaneous closes of DISTINCT windows are legal.
      if (|(sn_valid & sn_ok & task_vme_class_q & task_end_ok_w))
        task_flags_collision_o <= 1'b1;
      // The endpoint's accepted bit establishes ownership. All five TaskKey
      // fields may legitimately be zero for the first task of the first root.
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (core_entry_start_valid[c]) begin
          task_vme_class_q[c] <= lc_ctx_native_class[c];
`ifdef CN_CU_EXEC_N1
          if(cu_exec_session_i) task_vme_class_q[c]<=cu_live[c];
          saved_exec_epoch[c]<=ep_launch_program_flat[(c*BIND_ID_W+6)*64+:64];
`endif
          saved_owner_gen[c] <= ep_ctx_owner[c].ctx.ctx_generation[15:0];
          saved_lg[c]  <= ep_ctx_owner[c].task_key.launch_generation;
          saved_rlg[c] <= ep_ctx_owner[c].task_key.root_launch_generation;
          saved_do[c]  <= ep_ctx_owner[c].task_key.dispatch_ordinal;
          saved_tid[c] <= ep_ctx_owner[c].task_key.task_id;
          saved_ch[c]  <= ep_ctx_owner[c].task_key.context_handle;
          saved_owner_valid[c] <= ep_ctx_accepted[c] &&
              (ep_ctx_owner[c].ctx.ctx_slot == 64'(c)) &&
              (ep_ctx_owner[c].ctx.ctx_generation == 64'(core_per_ctx_gen[c*16 +: 16]));
        end
`ifdef CN_CU_R5_EXEC
        if (cu_exec_session_i && entry_start_gated_w[c]) task_vme_class_q[c] <= cu_live[c];
`endif
      end
    end
  end

`ifdef CN_CU_EXEC_N1
  `include "cu_exec_integration.svh"
`endif
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_native_result
    assign task_flags_valid_o[c] = sn_valid[c] && !sn_valid_q[c] && sn_ok[c] && task_vme_class_q[c];
    assign task_flags_vme_valid_o[c] = sn_vme_valid[c];
    assign task_flags_ctx_generation_o[c] = sn_gen[c];
    assign task_flags_program_id_o[c] = sn_pid[c];
    assign task_flags_program_version_o[c] = sn_ver[c];
`ifdef CN_CU_EXEC_N1
    assign task_flags_program_epoch_o[c]=cu_exec_session_i ? saved_exec_epoch[c] : 64'(sn_epoch[c]);
`else
    assign task_flags_program_epoch_o[c] = sn_epoch[c];
`endif
    assign task_flags_slot_address_o[c] = sn_slot[c];
    assign task_flags_rvv_fflags_o[c] = sn_rvv[c];
    assign task_flags_rvv_vxsat_o[c] = sn_xs[c];
    assign task_flags_vme_fflags_o[c] = sn_vme[c];
    assign task_flags_task_valid_o[c] = saved_owner_valid[c] && saved_owner_gen[c] == sn_gen[c];
    assign task_flags_task_launch_generation_o[c] = saved_lg[c];
    assign task_flags_task_root_launch_generation_o[c] = saved_rlg[c];
    assign task_flags_task_dispatch_ordinal_o[c] = saved_do[c];
    assign task_flags_task_task_id_o[c] = saved_tid[c];
    assign task_flags_task_context_handle_o[c] = saved_ch[c];
  end

  vme_launch_mover #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .DESC_COUNT(3), .EP_DESC_SLOTS(EP_DESC_SLOTS)
  ) u_mover (
    .clk(clk), .rst_n(rst_n),
    .launch_closed_i(ep_launch_closed), .launch_count_i(ep_launch_count),
    .launch_desc_flat_i(ep_launch_desc_flat),
    .ctx_accepted_i(ep_ctx_accepted), .ctx_cancelled_i(ep_ctx_cancelled),
    .setup_ready_i(lc_setup_ready), .place_valid_i(ep_place_valid),
    .place_ctx_generation_i(ep_place_ctx_gen),
    .place_arena_generation_i(ep_place_arena_gen),
    .place_reserved_bytes_i(ep_place_reserved),
     .ctx_owner_i(ep_ctx_owner),
`ifdef CN_CU_R5_EXEC
    .ctx_native_vme_i(cu_exec_session_i ? '0 : lc_ctx_native_class),
`else
    .ctx_native_vme_i(lc_ctx_native_class),
`endif
    .mfe_desc_valid_o(mv_desc_valid), .mfe_desc_ready_i(mv_desc_ready),
    .mfe_desc_o(mv_desc),
`ifdef CN_CU_EXEC_N1
    .mfe_term_valid_i(!cu_exec_session_i && mfe_term_valid), .mfe_term_fire_i(!cu_exec_session_i && mfe_term_fire_w),
`else
    .mfe_term_valid_i(mfe_term_valid), .mfe_term_fire_i(mfe_term_fire_w),
`endif
    .mfe_term_ready_o(mv_term_ready), .mfe_term_i(mfe_term),
    .mfe_cancel_valid_o(mv_cancel_valid),
    .mfe_cancel_txn_o(mv_cancel_txn),
    .final_store_visible_i(final_store_visible_q),
    .inputs_ready_o(mv_inputs_ready), .input_done_o(mv_input_done),
    .output_ready_o(mv_output_ready),
    .phase_valid_o(mv_phase_valid), .phase_ready_i(mv_phase_ready),
    .phase_owner_o(mv_phase_owner), .phase_direction_o(mv_phase_dir),
    .busy_o(mv_busy), .work_pending_o(mv_work_pending), .outstanding_o(mv_outstanding),
    .fault_o(mv_fault), .cancelled_o(mv_cancelled), .state_o(mv_state)
  );
`endif

  // placement/binding fanout (launch_ctl is the only driver)
  assign place_valid = lc_place_valid;
  assign lc_place_ready = place_ready;
  assign lc_place_reject = place_reject;
  assign place_ctx = lc_place_ctx;
  assign place_frame = lc_place_frame;
  assign mfe_bind_valid = lc_bind_valid;
  assign lc_bind_ready = mfe_bind_ready;
  assign mfe_bind = lc_bind;

  // allocation fanout
`ifndef CN_VME_NATIVE
  assign ev_alloc_valid = lc_alloc_valid;
  assign lc_alloc_ready = ev_alloc_ready;
  assign lc_alloc_reject = ev_alloc_reject;
  assign ev_alloc_key = lc_alloc_key;
  assign ev_alloc_kind = lc_alloc_kind;
  assign ev_alloc_producer = lc_alloc_producer;
  assign ev_alloc_future = lc_alloc_future;
`endif

  // exec refs fanout (launch_ctl is the only driver)
  assign is_exec_inc = lc_exec_inc;
  assign is_exec_dec = lc_exec_dec;
  assign is_exec_prog = lc_exec_prog;
  assign is_exec_epoch = lc_exec_epoch;

  // terminal consumption: only when the completion path can accept this cycle
  // or the completion buffer is empty (it fires the completion next cycle).
  assign lc_term_ready = !lc_comp_valid || lc_comp_ready;
`ifndef CN_VME_NATIVE
  assign mfe_term_ready = lc_term_ready;
`endif

  // ==================================================================
  // core context wiring
  // ==================================================================
  assign core_wait_busy = ev_armed;
`ifdef CN_VME_NATIVE
  // FAILED remains a fail-stop issue gate. Once its obligations have actually
  // closed, it is not a backend resource: an unaccepted or cancelled owner
  // already cannot issue, and must be able to drain through the endpoint.
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_region_hold
    wire cancel_live = core_cancel_valid[c] &&
        (core_cancel_gen[c*16 +: 16] == core_per_ctx_gen[c*16 +: 16]);
    assign core_region_busy[c] = native_region_busy[c] &&
        !(native_region_ended[c] && (!core_ctx_accepted[c] || cancel_live));
  end
  assign region_ended = native_region_ended;
`else
  assign core_region_busy = '0;
  assign region_ended = {CONTEXT_COUNT{1'b1}};
`endif
  assign core_park = '0;
  assign core_park_gen = '0;
`ifdef CN_CU_EXEC_N1
  assign core_cancel_valid = cu_fail_stop;
`else
  assign core_cancel_valid = ep_ctx_cancelled;
`endif
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_ctxwire
    assign core_cancel_gen[c*16 +: 16] = ep_ctx_owner[c].ctx.ctx_generation[15:0];
    // w4 closure: no outstanding LSU records AND no MFE inflight for the context
`ifdef CN_CU_EXEC_N1
    assign no_old_inflight[c] = cu_exec_session_i ? cu_late_closed[c] : lsu_outstanding[c]==0;
    assign w4_closed[c] = no_old_inflight[c] && !(cu_exec_session_i && cu_outstanding[c]);
`else
    assign w4_closed[c] = (lsu_outstanding[c] == 32'd0);
    assign no_old_inflight[c] = (lsu_outstanding[c] == 32'd0);
`endif
  end
  logic [CONTEXT_COUNT-1:0] lc_pending_launch;
  assign core_pending_launch = lc_pending_launch;

  // ==================================================================
  // retire record assembly
  // ==================================================================
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_retire
    for (genvar l = 0; l < RETIRE_LANES; l++) begin : g_lane
      localparam int SLOT = c * RETIRE_LANES + l;
      wire lane_v = rt_dbg_valid[SLOT] && rt_owner_valid[SLOT];
      assign retire_valid_o[SLOT] = lane_v;
      wire [511:0] rec;
      assign rec[31:0]    = 32'(c);                                   // ctx_slot
      assign rec[63:32]   = {16'd0, rt_owner_gen[SLOT*16 +: 16]};     // ctx_generation
      assign rec[95:64]   = rt_owner_seq[SLOT*32 +: 32];              // op_seq
      assign rec[127:96]  = {24'd0, rt_owner_subop[SLOT*8 +: 8]};     // subop_id
      assign rec[159:128] = rt_dbg_pc[SLOT*32 +: 32];                 // pc
      assign rec[191:160] = rt_dbg_inst[SLOT*32 +: 32];               // instruction
      assign rec[223:192] = {25'd0, rt_dbg_idx[SLOT*7 +: 7]};         // raw_debug_idx
      assign rec[255:224] = rt_dbg_data[SLOT*32 +: 32];               // scalar_data_low32
      assign rec[287:256] = {31'd0, rt_dbg_trap[SLOT]};               // trap
      assign rec[319:288] = {31'd0, rt_delta_valid[SLOT]};            // flags_valid
      assign rec[351:320] = {27'd0, rt_delta_packed[SLOT*8 +: 5]};    // fflags
      assign rec[383:352] = {31'd0, rt_delta_packed[SLOT*8 + 5]};     // vxsat
      assign rec[415:384] = {31'd0, rt_delta_packed[SLOT*8 + 6]};     // replace_fflags
      assign rec[447:416] = {31'd0, rt_delta_packed[SLOT*8 + 7]};     // replace_vxsat
      assign rec[479:448] = '0;                                       // commits_frm
      assign rec[511:480] = '0;                                       // frm_value
      assign retire_records_o[SLOT*512 +: 512] = rec;
    end
  end
  // zero the slots beyond CONTEXT_COUNT*RETIRE_LANES
  for (genvar s = CONTEXT_COUNT*RETIRE_LANES; s < 16; s++) begin : g_rzero
    assign retire_valid_o[s] = 1'b0;
    assign retire_records_o[s*512 +: 512] = '0;
  end

  // ==================================================================
  // fetch path: core ibus -> l1_program_port per-context channels
  // ==================================================================
  // The C030 port key is {ctx_slot, gen16, epoch32, reqid32} packed MSB-first;
  // the core export is already in that order at 82 bits (C2) / 81 bits (C1
  // carries no ctx_slot bit and the wrapper left-pads it).
  logic        fet_valid [CONTEXT_COUNT], fet_ready [CONTEXT_COUNT];
  logic [(CTX_AW+16+32+32)-1:0] fet_key [CONTEXT_COUNT];
  logic [31:0] fet_addr [CONTEXT_COUNT];
  logic [7:0]  fet_len  [CONTEXT_COUNT];
  logic        prog_rsp_valid, prog_rsp_ready;
  logic [(CTX_AW+16+32+32)-1:0] prog_rsp_key;
  logic [255:0] prog_rsp_data;
  logic        prog_rsp_fault;
  logic [3:0]  prog_rsp_code;

  l1_program_port #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .FETCH_OUTSTANDING(2), .SRAM_BYTES(SRAM_BYTES),
    .FETCH_BYTES(32), .WORD_BYTES(4), .PROG_ID_W(8), .EPOCH_W(32), .INSTALL_EPOCH_W(INSTALL_EPOCH_BITS)
  ) u_prog_port (
    .clk, .rst_n,
    .ins_valid(ins_valid), .ins_ready(ins_ready), .ins_addr(ins_addr),
    .ins_data(ins_data), .ins_be(ins_be), .ins_prog_id(ins_prog_id), .ins_epoch(ins_epoch),
    .ins_rsp_valid(ins_rsp_valid), .ins_rsp_ready(ins_rsp_ready),
    .ins_rsp_code(ins_rsp_code), .ins_rsp_prog_id(ins_rsp_prog_id),
    .ins_rsp_epoch(ins_rsp_epoch),
    .fet_valid(fet_valid), .fet_ready(fet_ready), .fet_key(fet_key),
    .fet_addr(fet_addr), .fet_len(fet_len),
    .rsp_valid(prog_rsp_valid), .rsp_ready(prog_rsp_ready),
    .rsp_key(prog_rsp_key), .rsp_data(prog_rsp_data),
    .rsp_fault(prog_rsp_fault), .rsp_code(prog_rsp_code),
    .ref_inc_valid(is_exec_inc), .ref_dec_valid(is_exec_dec),
    .ref_prog_id(is_exec_prog), .ref_epoch(is_exec_epoch),
    .fetch_accepted_o(), .rsp_delivered_o(), .install_beats_o(), .port_busy_o(),
    .bound_hits_o(), .inf_o(), .invariant_error_o()
  );

  // fetch staging: the core's legacy IBus phase expects same-cycle data at
  // the accept edge; the real C030 port is multi-cycle keyed. The adapter
  // holds ibus_ready low until the response is staged (rtl/top/
  // ibus_fetch_adapter.sv), so timing is never faked and identity is
  // forwarded verbatim in both directions.
  localparam int unsigned FKEY_W = CTX_AW + 16 + 32 + 32;
  logic        fa_pfet_valid, fa_pfet_ready;
  logic [FKEY_W-1:0] fa_pfet_key;
  logic [31:0]  fa_pfet_addr;
  logic [7:0]   fa_pfet_len;
  logic         fa_prsp_ready;
  logic [255:0] fa_bus_rdata;
  logic         fa_bus_fault_valid;
  logic [31:0]  fa_bus_fault_addr;
  logic         fa_inv_err;

  ibus_fetch_adapter #(
    .KEY_W(FKEY_W)
  ) u_fetch_adapter (
    .clk, .rst_n,
    .bus_valid_i(core_ibus_valid),
    .bus_ready_o(core_ibus_ready),
    .bus_addr_i(core_ibus_addr),
    .key_valid_i(core_fkey_valid),
    .key_i(core_fkey[FKEY_W:1]),
    .fetch_allow_i(is_fetch_allow),
    .bus_rdata_o(fa_bus_rdata),
    .bus_fault_valid_o(fa_bus_fault_valid),
    .bus_fault_addr_o(fa_bus_fault_addr),
    .pfet_valid_o(fa_pfet_valid),
    .pfet_ready_i(fa_pfet_ready),
    .pfet_key_o(fa_pfet_key),
    .pfet_addr_o(fa_pfet_addr),
    .pfet_len_o(fa_pfet_len),
    .prsp_valid_i(prog_rsp_valid),
    .prsp_ready_o(fa_prsp_ready),
    .prsp_key_i(prog_rsp_key),
    .prsp_data_i(prog_rsp_data),
    .prsp_fault_i(prog_rsp_fault),
    .invariant_error_o(fa_inv_err)
  );

  // the staged response is the core's same-cycle ibus data, driven
  // combinationally only while the adapter completes the beat.
  assign core_ibus_rdata = fa_bus_rdata;

  // adapter single request channel -> per-context program port channels,
  // demuxed strictly by the key's Context field.
  wire [CTX_AW-1:0] fa_key_ctx = (CTX_AW == 0) ? '0 : fa_pfet_key[FKEY_W-1 -: CTX_AW];
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_fetch
    assign fet_valid[c] = fa_pfet_valid && ((CTX_AW == 0) || (fa_key_ctx == CTX_AW'(c)));
    assign fet_key[c]  = fa_pfet_key;
    assign fet_addr[c] = fa_pfet_addr;
    assign fet_len[c]  = fa_pfet_len;
  end
  assign fa_pfet_ready = fet_ready[(CTX_AW == 0) ? 0 : int'(fa_key_ctx)];
  assign prog_rsp_ready = fa_prsp_ready;
  assign core_fkey[0] = 1'b0;
  // fetch gate output toward install_service: address of the offered request
  assign is_fetch_addr = core_ibus_addr;

  // ==================================================================
  // counters / fatal projection
  // ==================================================================
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      posedge_q <= '0;
      dbg_w0_q <= '0;
      fatal_q <= '0;
    end else begin
      posedge_q <= posedge_q + 64'd1;
      if (g2t_valid[0] && g2t_ready[0]) dbg_w0_q <= cf(g2t_frame_flat, 0)[63:0];
      // C ABI fatal is for transport/invariant/crash paths only. Real
      // architectural/engine faults go through first_fault_latch above and
      // reach Group as FAULT_REPORT, never as a fatal conversion.
      if ((fatal_q == 32'd0) && ep_proto_err) fatal_q <= 32'd1;
      // code 2 is a launch-setup invariant: launch_ctl's own, or the MFE
      // binding table refusing the launch's install (a conflicting or stale
      // replay; otherwise the launch would stall in LS_BIND silently).
      if ((fatal_q == 32'd0) && (lc_inv_err || mfe_bind_conflict)) fatal_q <= 32'd2;
      if ((fatal_q == 32'd0) && mb_inv_err)   fatal_q <= 32'd4;
      if ((fatal_q == 32'd0) && cp_inv_err)   fatal_q <= 32'd5;
      if ((fatal_q == 32'd0) && mfe_inv_err)  fatal_q <= 32'd6;
`ifdef CN_CU_EXEC_N1
      if ((fatal_q==0) && cu_table_fault) fatal_q<=32'd8;
`endif
`ifdef CN_VME_NATIVE
      if ((fatal_q == 32'd0) && vec_bridge_inv) fatal_q <= 32'd7;
`endif
    end
  end

  // unused endpoint inputs wired above; the backend drain generation mirror
  // is the Core's own per-context generation, zero-extended.
  logic unused_ok;
  // vme_slot_policy_missing_w is the policy store's per-slot DIAGNOSTIC level
  // (normal for scalar/RVV installs) and lc_native_launch_held is launch_ctl's
  // per-context hold status: both terminate here as diagnostics, never as
  // fault inputs.
  assign unused_ok = &{1'b0, ep_ctx_executable, ep_ctx_final, lc_gen_flat,
                       ep_inv_alloc[63:0], ep_inv_gen[63:0],
`ifdef CN_CU_EXEC_N1
                       cu_helper_pc,
`endif
                       vme_slot_policy_missing_w, lc_native_launch_held};

`ifndef SYNTHESIS
`ifdef VERILATOR
  // C048: the CN_VME_NATIVE C ABI enables the C041 probe too; the same taps exist
  // on the VME top, so the probe include is not scalar-excluded.
  `include "c041_probe_inc.svh"
  `include "rvv_service_probe_inc.svh"
`ifdef CN_CU_EXEC_N1
  `include "cu_probe_inc.svh"
`endif
`endif

  // tile-level composition invariants
  always_ff @(posedge clk) begin
    if (rst_n && CONTEXT_COUNT * RETIRE_LANES > 16) begin
      $fatal(1, "C040E_ASSERT context count x retirement lanes exceeds the 16-slot retire view");
    end
  end

`ifdef VERILATOR
  // C041 storeComplete join proof. The LSU's pulse is the acceptance of
  // exactly one COMPLETED store response on the pulse's Context channel, and
  // the owner that response echoes carries every tag field the emission's own
  // wire carries. The sink side needs no proof of its own: it is the pipeline
  // output of those very pulse fields.
  always_ff @(posedge clk) begin
    if (rst_n && store_completion_delay_cycles_i > SC_DELAY_MAX) begin
      $fatal(1, "C041_SC_ASSERT store-completion delay exceeds the pipeline depth");
    end
    if (rst_n && core_sc_src_valid) begin
      automatic int unsigned c = int'(core_sc_src_ctx_slot);
      if (c >= CONTEXT_COUNT || !sc_src_fire[c]) begin
        $fatal(1, "C041_SC_ASSERT a storeComplete pulse without a COMPLETED store response acceptance");
      end
      if (core_sc_src_carried[0] && (sc_in.echo_slot[0] != core_sc_src_ctx_slot)) begin
        $fatal(1, "C041_SC_ASSERT pulse ctx_slot differs from the response owner");
      end
      if (core_sc_src_carried[1] && (sc_in.echo_generation != core_sc_src_ctx_generation)) begin
        $fatal(1, "C041_SC_ASSERT pulse ctx_generation differs from the response owner");
      end
      if (core_sc_src_carried[2] && (sc_in.echo_op_seq != core_sc_src_owner_op_seq)) begin
        $fatal(1, "C041_SC_ASSERT pulse owner_op_seq differs from the response owner");
      end
    end
  end
`endif
`endif
endmodule
