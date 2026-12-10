// c041_probe_inc.svh — C041 verification-only passive probe taps.
//
// This file is INCLUDED once inside the module body of coral_tile_scalar_top
// (the parent's one-line integration insertion, after the retire record
// assembly and before the final counters block). It must never be compiled
// as a standalone compilation unit.
//
// Read-only observational wires ONLY: every declaration here is a `wire`
// driven by exactly one continuous assignment from a pre-existing net,
// port or hierarchical (dotted) reference. No probe wire feeds any
// functional logic: the tile's behaviour is bit-identical whether the C
// host consumes these wires or not. The `/*verilator public_flat*/`
// metacomments force the wires (and transitively their observed sources)
// to survive Verilator dead-code elimination so the C++ probe in
// sim/cabi/cn_abi.cc can read them from the model root.
//
// Sources are the REAL registers/wires, never reconstructions:
//   - endpoint internals (cmd port, ledger client, terminal store) and the
//     arena_ledger per-bank debug outputs, referenced hierarchically —
//   - the core wrapper's own observability ports (io_ctx_*) at u_core;
//   - core-internal architectural storage (banked RF/FPR/CSR registers and
//     the dispatch/scheduler boundary) referenced hierarchically into the
//     emitted core. These paths depend on the pinned emission instance names
//     (u_core.u_core.score.{regfile,fRegfile,csr}.banks_N / .dispatch /
//     .retirement_buffer.partitions_N) exactly as the pinned emit stands.
//
// Nothing in this file advances the clock, evaluates logic, or re-samples:
// the C++ probe reads these wires at the sole P1 pre-edge point of bp_tick.

`ifdef CN_VME_NATIVE
// Observe the very SRAM port that updates mem_data/mem_bval, not the
// DBus offer: a suppressed byte has no effect even if the Core requested it.
wire [CONTEXT_COUNT-1:0] cnpr_vec_wfire /*verilator public_flat*/;
wire [31:0] cnpr_vec_en [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_vec_row [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_vec_pc [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_vec_seq [CONTEXT_COUNT] /*verilator public_flat*/;
wire [15:0] cnpr_vec_gen [CONTEXT_COUNT] /*verilator public_flat*/;
wire [7:0] cnpr_vec_sub [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_vec_bank [CONTEXT_COUNT] /*verilator public_flat*/;
for (genvar c049 = 0; c049 < CONTEXT_COUNT; c049++) begin : g_c049_bank_observer
  assign cnpr_vec_wfire[c049] = u_lsu.vec_own[c049] && u_lsu.ubank.wfire[c049]
                               && !u_lsu.ubank.req_accept[c049];
  assign cnpr_vec_en[c049] = u_lsu.ubank.wcur_en[c049];
  // Both DBus rows and the current Frame stripe bases are bank-word aligned.
  assign cnpr_vec_row[c049] = u_lsu.v_addr[c049];
  assign cnpr_vec_pc[c049] = u_lsu.v_pc[c049];
  assign cnpr_vec_seq[c049] = u_lsu.v_owner[c049].owner_op_seq;
  assign cnpr_vec_gen[c049] = u_lsu.v_owner[c049].ctx_generation;
  assign cnpr_vec_sub[c049] = u_lsu.v_owner[c049].subop_id;
  assign cnpr_vec_bank[c049] = 32'(u_lsu.ubank.wcur_bank[c049]);
end
`endif

// -------------------------------------------------------------------------
// endpoint lifecycle command port (CMD_DRAIN / CMD_FINISH acceptance) and
// the terminal store's actual stored-terminal resolution.
// -------------------------------------------------------------------------
wire         cnpr_ep_cmd_valid /*verilator public_flat*/;
wire [1:0]   cnpr_ep_cmd_kind /*verilator public_flat*/;
wire         cnpr_ep_cmd_ready /*verilator public_flat*/;
wire         cnpr_ep_cmd_reject /*verilator public_flat*/;
wire [5:0]   cnpr_ep_cmd_tix /*verilator public_flat*/;
wire         cnpr_ep_cmd_exec_drained /*verilator public_flat*/;
wire         cnpr_ep_cmd_no_old_inflight /*verilator public_flat*/;
wire         cnpr_ep_cmd_region_ended /*verilator public_flat*/;
wire [1:0]   cnpr_ep_fin_status /*verilator public_flat*/;
wire [63:0]  cnpr_ep_fin_ref /*verilator public_flat*/;
wire [511:0] cnpr_ep_cmd_owner_flat /*verilator public_flat*/;
assign cnpr_ep_cmd_valid          = u_endpoint.cmd_valid;
assign cnpr_ep_cmd_kind           = u_endpoint.cmd_kind;
assign cnpr_ep_cmd_ready          = u_endpoint.ts_cmd_ready;
assign cnpr_ep_cmd_reject         = u_endpoint.ts_cmd_reject;
assign cnpr_ep_cmd_tix            = u_endpoint.cmd_tix;
assign cnpr_ep_cmd_exec_drained   = u_endpoint.cmd_exec_drained;
assign cnpr_ep_cmd_no_old_inflight = u_endpoint.cmd_no_old_inflight;
assign cnpr_ep_cmd_region_ended   = u_endpoint.cmd_region_ended;
assign cnpr_ep_fin_status         = u_endpoint.terminals.fin_status;
assign cnpr_ep_fin_ref            = u_endpoint.terminals.fin_ref;
assign cnpr_ep_cmd_owner_flat    = u_endpoint.cmd_owner;

// -------------------------------------------------------------------------
// endpoint ledger client reply channel (local reclaim) and pool version.
// -------------------------------------------------------------------------
wire         cnpr_ep_reply_fire /*verilator public_flat*/;
wire [3:0]   cnpr_ep_lc_op /*verilator public_flat*/;
wire [5:0]   cnpr_ep_lc_tix /*verilator public_flat*/;
wire [6:0]   cnpr_ep_lg_rsp_code /*verilator public_flat*/;
wire [63:0]  cnpr_ep_pool_version /*verilator public_flat*/;
assign cnpr_ep_reply_fire   = u_endpoint.reply_fire;
assign cnpr_ep_lc_op        = u_endpoint.lc_op;
assign cnpr_ep_lc_tix       = u_endpoint.lc_tix;
assign cnpr_ep_lg_rsp_code  = u_endpoint.lg_rsp_code;
assign cnpr_ep_pool_version = u_endpoint.pool_version;

// arena_ledger per-bank byte-accounting debug outputs (BYTE_AW = 17 bits per
// bank, BANKS = 16): the ledger's own real counters, never recomputed.
wire [271:0] cnpr_ep_dbg_held_bytes /*verilator public_flat*/;
wire [271:0] cnpr_ep_dbg_bound_bytes /*verilator public_flat*/;
wire [271:0] cnpr_ep_dbg_free_bytes /*verilator public_flat*/;
assign cnpr_ep_dbg_held_bytes  = u_endpoint.ledger.dbg_held_bytes;
assign cnpr_ep_dbg_bound_bytes = u_endpoint.ledger.dbg_bound_bytes;
assign cnpr_ep_dbg_free_bytes  = u_endpoint.ledger.dbg_free_bytes;

// -------------------------------------------------------------------------
// ticket table (TICKET_ENTRIES entries; entry t at [t*64 +: 64] / bit t).
// These are the arrays ticket_owner() composes owners from, elementwise by
// constant index (dotted references with variable index are unsupported).
// -------------------------------------------------------------------------
wire [TICKET_ENTRIES*64-1:0] cnpr_ep_tk_launch_flat /*verilator public_flat*/;
wire [TICKET_ENTRIES*64-1:0] cnpr_ep_tk_root_flat /*verilator public_flat*/;
wire [TICKET_ENTRIES*64-1:0] cnpr_ep_tk_dispatch_flat /*verilator public_flat*/;
wire [TICKET_ENTRIES*64-1:0] cnpr_ep_tk_task_flat /*verilator public_flat*/;
wire [TICKET_ENTRIES*64-1:0] cnpr_ep_tk_handle_flat /*verilator public_flat*/;
wire [TICKET_ENTRIES*64-1:0] cnpr_ep_tk_gen_flat /*verilator public_flat*/;
wire [TICKET_ENTRIES*64-1:0] cnpr_ep_tk_arena_flat /*verilator public_flat*/;
wire [TICKET_ENTRIES-1:0]   cnpr_ep_tk_slot_flat /*verilator public_flat*/;
for (genvar cnpr_t = 0; cnpr_t < TICKET_ENTRIES; cnpr_t++) begin : gen_cnpr_tickets
  assign cnpr_ep_tk_launch_flat[cnpr_t*64 +: 64]   = u_endpoint.tk_launch[cnpr_t];
  assign cnpr_ep_tk_root_flat[cnpr_t*64 +: 64]     = u_endpoint.tk_root[cnpr_t];
  assign cnpr_ep_tk_dispatch_flat[cnpr_t*64 +: 64] = u_endpoint.tk_dispatch[cnpr_t];
  assign cnpr_ep_tk_task_flat[cnpr_t*64 +: 64]     = u_endpoint.tk_task[cnpr_t];
  assign cnpr_ep_tk_handle_flat[cnpr_t*64 +: 64]   = u_endpoint.tk_handle[cnpr_t];
  assign cnpr_ep_tk_gen_flat[cnpr_t*64 +: 64]      = u_endpoint.tk_gen[cnpr_t];
  assign cnpr_ep_tk_arena_flat[cnpr_t*64 +: 64]    = u_endpoint.tk_arena[cnpr_t];
  assign cnpr_ep_tk_slot_flat[cnpr_t]              = u_endpoint.tk_slot[cnpr_t];
end

// -------------------------------------------------------------------------
// endpoint per-context owner/placement projections (already top-level nets;
// the public metacomments only pin their survival).
// -------------------------------------------------------------------------
wire [CONTEXT_COUNT*512-1:0] cnpr_ep_ctx_owner_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*64-1:0]  cnpr_ep_place_ctx_gen_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*64-1:0]  cnpr_ep_place_arena_gen_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*64-1:0]  cnpr_ep_place_stripe_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*64-1:0]  cnpr_ep_place_reserved_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]     cnpr_ep_place_valid_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*BANKS*BYTE_AW-1:0] cnpr_ep_place_bank_base_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*BANKS*BYTE_AW-1:0] cnpr_ep_place_bank_bytes_flat /*verilator public_flat*/;
for (genvar cnpr_c = 0; cnpr_c < CONTEXT_COUNT; cnpr_c++) begin : gen_cnpr_epctx
  assign cnpr_ep_ctx_owner_flat[cnpr_c*512 +: 512]    = ep_ctx_owner[cnpr_c];
  assign cnpr_ep_place_ctx_gen_flat[cnpr_c*64 +: 64]  = ep_place_ctx_gen[cnpr_c*64 +: 64];
  assign cnpr_ep_place_arena_gen_flat[cnpr_c*64 +: 64] = ep_place_arena_gen[cnpr_c*64 +: 64];
  assign cnpr_ep_place_stripe_flat[cnpr_c*64 +: 64]   = ep_place_stripe[cnpr_c*64 +: 64];
  assign cnpr_ep_place_reserved_flat[cnpr_c*64 +: 64] = ep_place_reserved[cnpr_c*64 +: 64];
  assign cnpr_ep_place_valid_flat[cnpr_c]             = ep_place_valid[cnpr_c];
  assign cnpr_ep_place_bank_base_flat[cnpr_c*BANKS*BYTE_AW +: BANKS*BYTE_AW] =
    ep_place_bank_base[cnpr_c*BANKS*BYTE_AW +: BANKS*BYTE_AW];
  assign cnpr_ep_place_bank_bytes_flat[cnpr_c*BANKS*BYTE_AW +: BANKS*BYTE_AW] =
    ep_place_bank_bytes[cnpr_c*BANKS*BYTE_AW +: BANKS*BYTE_AW];
end

// -------------------------------------------------------------------------
// T-09: independent reads from the LSU delivery path and the *oldest occupied* ROB row.
// Keep this C2-only hierarchical reference out of the C1 emission entirely.
wire [2:0] cnpr_t09_stage /*verilator public_flat*/ = {t09_deliver, t09_busy, t09_take};
wire cnpr_t09_req_fire /*verilator public_flat*/ = t09_hold_load_cycles_i != 0 &&
    lsu_req_valid[0] && lsu_req_ready[0] && !lsu_req[0].write;
wire [63:0] cnpr_t09_req_key /*verilator public_flat*/ =
    {smem_req_owner_slot[7:0], smem_req_owner_gen[15:0], smem_req_owner_seq[31:0], smem_req_owner_subop[7:0]};
wire [31:0] cnpr_t09_req_pc /*verilator public_flat*/ = smem_req_pc[31:0];
wire [63:0] cnpr_t09_rsp_key /*verilator public_flat*/ =
    {smem_rsp_owner_slot[7:0], smem_rsp_owner_gen[15:0], smem_rsp_owner_seq[31:0], smem_rsp_owner_subop[7:0]};
wire [31:0] cnpr_t09_rsp_pc /*verilator public_flat*/ = smem_rsp_pc[31:0];
wire [31:0] cnpr_t09_rsp_data /*verilator public_flat*/ = smem_rsp_data[31:0];
wire cnpr_t09_head_live /*verilator public_flat*/;
wire [63:0] cnpr_t09_head_key /*verilator public_flat*/;
wire [31:0] cnpr_t09_head_pc /*verilator public_flat*/;
wire [31:0] cnpr_t09_head_inst /*verilator public_flat*/;
`ifndef NEXUS_CORE_C1
`define CN_T09_HEAD u_core.u_core.score.retirement_buffer.partitions_0.instBuffer
assign cnpr_t09_head_live = `CN_T09_HEAD.io_nEnqueued != 0;
assign cnpr_t09_head_key = {8'(`CN_T09_HEAD.io_dataOut_0_owner_ctx_slot),
                            `CN_T09_HEAD.io_dataOut_0_owner_ctx_generation,
                            `CN_T09_HEAD.io_dataOut_0_owner_owner_op_seq,
                            `CN_T09_HEAD.io_dataOut_0_owner_subop_id};
assign cnpr_t09_head_pc = `CN_T09_HEAD.io_dataOut_0_addr;
assign cnpr_t09_head_inst = `CN_T09_HEAD.io_dataOut_0_inst;
`undef CN_T09_HEAD
`else
assign {cnpr_t09_head_live, cnpr_t09_head_key, cnpr_t09_head_pc, cnpr_t09_head_inst} = '0;
`endif

// -------------------------------------------------------------------------
// C041 store-completion latency: the two real transfers of every
// storeComplete pulse of the Core (both sides of the storeComplete tap: the
// tap block in the parent and rtl/top/gen_core_store_tap.py).
//   cnpr_sc_src_*: the LSU's storeComplete at the source edge S.
//   cnpr_sc_dst_*: the pulse standing at the retirement partition bank's
//     input (the sink) at its delivered edge S + delay (S when delay is 0).
// The pulse's identity for evidence is the full owner of the COMPLETED
// transport response the pulse settles (the request's own echo, which the LSU
// matches against its record before it emits the pulse); it rides with the
// pulse through the latency and is read here at the two edges. The parent's
// C041_SC_ASSERT proofs tie it to the emission's own tag fields.
// cnpr_sc_delay_max is a build fact (the latency pipeline depth).
// -------------------------------------------------------------------------
wire                        cnpr_sc_src_valid /*verilator public_flat*/;
wire [31:0]                 cnpr_sc_src_slot /*verilator public_flat*/;
wire [15:0]                 cnpr_sc_src_generation /*verilator public_flat*/;
wire [31:0]                 cnpr_sc_src_op_seq /*verilator public_flat*/;
wire [7:0]                  cnpr_sc_src_subop /*verilator public_flat*/;
wire                        cnpr_sc_dst_valid /*verilator public_flat*/;
wire [31:0]                 cnpr_sc_dst_slot /*verilator public_flat*/;
wire [15:0]                 cnpr_sc_dst_generation /*verilator public_flat*/;
wire [31:0]                 cnpr_sc_dst_op_seq /*verilator public_flat*/;
wire [7:0]                  cnpr_sc_dst_subop /*verilator public_flat*/;
wire [31:0]                 cnpr_sc_delay_max /*verilator public_flat*/;
assign cnpr_sc_src_valid      = core_sc_src_valid;
assign cnpr_sc_src_slot       = sc_in.echo_slot;
assign cnpr_sc_src_generation = sc_in.echo_generation;
assign cnpr_sc_src_op_seq     = sc_in.echo_op_seq;
assign cnpr_sc_src_subop      = sc_in.echo_subop;
assign cnpr_sc_dst_valid      = core_sc_sink_valid;
assign cnpr_sc_dst_slot       = sc_out.echo_slot;
assign cnpr_sc_dst_generation = sc_out.echo_generation;
assign cnpr_sc_dst_op_seq     = sc_out.echo_op_seq;
assign cnpr_sc_dst_subop      = sc_out.echo_subop;
assign cnpr_sc_delay_max      = SC_DELAY_MAX;

// launch entry facts (real launch_a0 write and entry start pulses).
// -------------------------------------------------------------------------
wire [CONTEXT_COUNT-1:0]    cnpr_launch_a0_valid /*verilator public_flat*/;
wire [31:0]                 cnpr_launch_a0_data /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]    cnpr_entry_start_valid /*verilator public_flat*/;
wire [CONTEXT_COUNT*32-1:0] cnpr_entry_pc_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*8-1:0] cnpr_launch_progress /*verilator public_flat*/;
wire [CONTEXT_COUNT*32-1:0] cnpr_window_cpu_base /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cnpr_window_valid /*verilator public_flat*/;
for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_probe_launch_progress
  assign cnpr_launch_progress[8*c +: 8] = {4'(u_launch.ls_state[c]), u_launch.ls_step[c]};
  assign cnpr_window_cpu_base[32*c +: 32] = u_lsu.c_windows[c][0].base;
  assign cnpr_window_valid[c] = u_lsu.c_windows[c][0].valid;
end
assign cnpr_launch_a0_valid  = core_launch_a0_valid;
assign cnpr_launch_a0_data   = core_launch_a0_data;
assign cnpr_entry_start_valid = core_entry_start_valid;
assign cnpr_entry_pc_flat    = core_entry_pc;

// -------------------------------------------------------------------------
// core observability boundary (io_ctx_*) at the wrapper: real counters.
// Widths per Context: nextOpSeq 32, robSpace 5, nRetired 4, fetchEpoch 32,
// waitReason 3, stall counters 16 each. fetchStaleRejected is tile-global.
// -------------------------------------------------------------------------
wire                          cnpr_core_issue_ctx /*verilator public_flat*/;
wire [31:0]                   cnpr_fetch_stale_rejected /*verilator public_flat*/;
wire [15:0]                   cnpr_stale_rf_rejected /*verilator public_flat*/;
wire [15:0]                   cnpr_stale_rob_rejected /*verilator public_flat*/;
wire [CONTEXT_COUNT*32-1:0]   cnpr_nextopseq_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*5-1:0]    cnpr_robspace_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*4-1:0]    cnpr_nretired_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*32-1:0]   cnpr_fetchepoch_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*3-1:0]    cnpr_waitreason_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*16-1:0]   cnpr_stall_event_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*16-1:0]   cnpr_stall_region_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*16-1:0]   cnpr_stall_fetch_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*16-1:0]   cnpr_stall_csr_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*16-1:0]   cnpr_stall_operand_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*16-1:0]   cnpr_stall_dest_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*16-1:0]   cnpr_stall_engineq_flat /*verilator public_flat*/;
assign cnpr_core_issue_ctx     = u_core.io_ctx_issueCtx;
assign cnpr_fetch_stale_rejected = u_core.io_ctx_fetchStaleRejected;
assign cnpr_stale_rf_rejected  = u_core.io_ctx_staleRfRejected;
assign cnpr_stale_rob_rejected = u_core.io_ctx_staleRobRejected;
assign cnpr_nextopseq_flat     = u_core.io_ctx_perCtxNextOpSeq_flat;
assign cnpr_robspace_flat      = u_core.io_ctx_perCtxRobSpace_flat;
assign cnpr_nretired_flat      = u_core.io_ctx_perCtxNRetired_flat;
assign cnpr_fetchepoch_flat    = u_core.io_ctx_perCtxFetchEpoch_flat;
assign cnpr_waitreason_flat    = u_core.io_ctx_perCtxWaitReason_flat;
assign cnpr_stall_event_flat   = u_core.io_ctx_perCtxStallCycles_event_flat;
assign cnpr_stall_region_flat  = u_core.io_ctx_perCtxStallCycles_region_flat;
assign cnpr_stall_fetch_flat   = u_core.io_ctx_perCtxStallCycles_fetch_flat;
assign cnpr_stall_csr_flat     = u_core.io_ctx_perCtxStallCycles_csr_flat;
assign cnpr_stall_operand_flat = u_core.io_ctx_perCtxStallCycles_operand_flat;
assign cnpr_stall_dest_flat    = u_core.io_ctx_perCtxStallCycles_dest_flat;
assign cnpr_stall_engineq_flat = u_core.io_ctx_perCtxStallCycles_engineQueue_flat;

// -------------------------------------------------------------------------
// Context 0 fetch bank (PerCtxFetchMux.io.inst(0)(i)): the pre-scheduler
// payload and its physical dequeue, on every edge. This is what the
// Scheduler's grant compacts into the dispatch bundle; it is never the
// peer's, so a held Context 0 stays observable while Context 1 is presented.
// -------------------------------------------------------------------------
wire [3:0]   cnpr_bank0_valid /*verilator public_flat*/;
wire [3:0]   cnpr_bank0_pop /*verilator public_flat*/;
wire [127:0] cnpr_bank0_pc_flat /*verilator public_flat*/;
wire [127:0] cnpr_bank0_inst_flat /*verilator public_flat*/;
assign cnpr_bank0_valid[0] = u_core.u_core.score.fetch.io_inst_0_0_valid;
assign cnpr_bank0_valid[1] = u_core.u_core.score.fetch.io_inst_0_1_valid;
assign cnpr_bank0_valid[2] = u_core.u_core.score.fetch.io_inst_0_2_valid;
assign cnpr_bank0_valid[3] = u_core.u_core.score.fetch.io_inst_0_3_valid;
assign cnpr_bank0_pop[0] = u_core.u_core.score.fetch.io_inst_0_0_valid &&
                           u_core.u_core.score.fetch.io_inst_0_0_ready;
assign cnpr_bank0_pop[1] = u_core.u_core.score.fetch.io_inst_0_1_valid &&
                           u_core.u_core.score.fetch.io_inst_0_1_ready;
assign cnpr_bank0_pop[2] = u_core.u_core.score.fetch.io_inst_0_2_valid &&
                           u_core.u_core.score.fetch.io_inst_0_2_ready;
assign cnpr_bank0_pop[3] = u_core.u_core.score.fetch.io_inst_0_3_valid &&
                           u_core.u_core.score.fetch.io_inst_0_3_ready;
assign cnpr_bank0_pc_flat[0*32 +: 32]   = u_core.u_core.score.fetch.io_inst_0_0_bits_addr;
assign cnpr_bank0_pc_flat[1*32 +: 32]   = u_core.u_core.score.fetch.io_inst_0_1_bits_addr;
assign cnpr_bank0_pc_flat[2*32 +: 32]   = u_core.u_core.score.fetch.io_inst_0_2_bits_addr;
assign cnpr_bank0_pc_flat[3*32 +: 32]   = u_core.u_core.score.fetch.io_inst_0_3_bits_addr;
assign cnpr_bank0_inst_flat[0*32 +: 32] = u_core.u_core.score.fetch.io_inst_0_0_bits_inst;
assign cnpr_bank0_inst_flat[1*32 +: 32] = u_core.u_core.score.fetch.io_inst_0_1_bits_inst;
assign cnpr_bank0_inst_flat[2*32 +: 32] = u_core.u_core.score.fetch.io_inst_0_2_bits_inst;
assign cnpr_bank0_inst_flat[3*32 +: 32] = u_core.u_core.score.fetch.io_inst_0_3_bits_inst;
// Context 1's pop exists only in the C2 emission (the C1 emission has no
// second bank); the dispatch-boundary acceptance of the selected Context.
wire [3:0] cnpr_bank1_pop;
`ifndef NEXUS_CORE_C1
assign cnpr_bank1_pop[0] = u_core.u_core.score.fetch.io_inst_1_0_valid &&
                           u_core.u_core.score.fetch.io_inst_1_0_ready;
assign cnpr_bank1_pop[1] = u_core.u_core.score.fetch.io_inst_1_1_valid &&
                           u_core.u_core.score.fetch.io_inst_1_1_ready;
assign cnpr_bank1_pop[2] = u_core.u_core.score.fetch.io_inst_1_2_valid &&
                           u_core.u_core.score.fetch.io_inst_1_2_ready;
assign cnpr_bank1_pop[3] = u_core.u_core.score.fetch.io_inst_1_3_valid &&
                           u_core.u_core.score.fetch.io_inst_1_3_ready;
`else
assign cnpr_bank1_pop = '0;
`endif
wire [3:0] cnpr_disp_pop_sel = cnpr_core_issue_ctx ? cnpr_bank1_pop : cnpr_bank0_pop;

// C2-only pre-arbitration heads and the two physical, unmerged GPR scoreboards.
// No port drives Core state. The host refuses this observation on C1.
wire [1:0]  cnpr_rf_head_valid /*verilator public_flat*/;
wire [63:0] cnpr_rf_head_pc /*verilator public_flat*/;
wire [63:0] cnpr_rf_head_inst /*verilator public_flat*/;
wire [63:0] cnpr_rf_regd /*verilator public_flat*/;
wire [63:0] cnpr_rf_comb /*verilator public_flat*/;
wire [31:0] cnpr_rf_generation /*verilator public_flat*/;
`ifndef NEXUS_CORE_C1
assign cnpr_rf_head_valid = {u_core.u_core.score.fetch.io_inst_1_0_valid, cnpr_bank0_valid[0]};
assign cnpr_rf_head_pc = {u_core.u_core.score.fetch.io_inst_1_0_bits_addr, cnpr_bank0_pc_flat[31:0]};
assign cnpr_rf_head_inst = {u_core.u_core.score.fetch.io_inst_1_0_bits_inst, cnpr_bank0_inst_flat[31:0]};
assign cnpr_rf_regd = {u_core.u_core.score.regfile.io_perCtxScoreboardRegd_1,
                       u_core.u_core.score.regfile.io_perCtxScoreboardRegd_0};
assign cnpr_rf_comb = {u_core.u_core.score.regfile.io_perCtxScoreboardComb_1,
                       u_core.u_core.score.regfile.io_perCtxScoreboardComb_0};
assign cnpr_rf_generation = core_per_ctx_gen;
`else
assign {cnpr_rf_head_valid, cnpr_rf_head_pc, cnpr_rf_head_inst,
        cnpr_rf_regd, cnpr_rf_comb, cnpr_rf_generation} = '0;
`endif

// -------------------------------------------------------------------------
// dispatch acceptance boundary (4 shared lanes): presentation and acceptance
// are separate real signals — io_inst_N_valid is the scheduler's offered
// lane; a valid lane without ready is the withheld suffix of a partial
// accept. io_dispatchOpSeq_N is the real lane allocation op_seq as presented
// to the retirement partition.
//
// Lane acceptance (ready) is the selected Context's PHYSICAL fetch-bank pop
// (PerCtxFetchMux.io.inst(issue_ctx)(i).ready) qualified by the offered
// valid. DispatchV2's own io_inst_N_ready output is not a stable hierarchy:
// an emission whose lane ready is constant (the C028 0302 non-prefix mutant)
// carries no such port. For every offered lane the two are the same edge by
// construction — Scheduler.io.fetch(c)(i).ready := io.selOH(c) && (selCancelled
// || io.instOut(i).ready) and a cancelled selection offers no valid lane —
// so valid-lane bytes are unchanged, a suffix lane an emission pops without
// dispatching shows valid=1, ready=1, and a lane that is not offered reports
// 0. Nothing here is inferred.
// -------------------------------------------------------------------------
wire [3:0]    cnpr_disp_valid /*verilator public_flat*/;
wire [3:0]    cnpr_disp_ready /*verilator public_flat*/;
wire [127:0]  cnpr_disp_pc_flat /*verilator public_flat*/;
wire [127:0]  cnpr_disp_inst_flat /*verilator public_flat*/;
wire [127:0]  cnpr_disp_opseq_flat /*verilator public_flat*/;
assign cnpr_disp_valid[0]  = u_core.u_core.score.dispatch.io_inst_0_valid;
assign cnpr_disp_valid[1]  = u_core.u_core.score.dispatch.io_inst_1_valid;
assign cnpr_disp_valid[2]  = u_core.u_core.score.dispatch.io_inst_2_valid;
assign cnpr_disp_valid[3]  = u_core.u_core.score.dispatch.io_inst_3_valid;
assign cnpr_disp_ready     = cnpr_disp_valid & cnpr_disp_pop_sel;
assign cnpr_disp_pc_flat[0*32 +: 32]   = u_core.u_core.score.dispatch.io_inst_0_bits_addr;
assign cnpr_disp_pc_flat[1*32 +: 32]   = u_core.u_core.score.dispatch.io_inst_1_bits_addr;
assign cnpr_disp_pc_flat[2*32 +: 32]   = u_core.u_core.score.dispatch.io_inst_2_bits_addr;
assign cnpr_disp_pc_flat[3*32 +: 32]   = u_core.u_core.score.dispatch.io_inst_3_bits_addr;
assign cnpr_disp_inst_flat[0*32 +: 32] = u_core.u_core.score.dispatch.io_inst_0_bits_inst;
assign cnpr_disp_inst_flat[1*32 +: 32] = u_core.u_core.score.dispatch.io_inst_1_bits_inst;
assign cnpr_disp_inst_flat[2*32 +: 32] = u_core.u_core.score.dispatch.io_inst_2_bits_inst;
assign cnpr_disp_inst_flat[3*32 +: 32] = u_core.u_core.score.dispatch.io_inst_3_bits_inst;
assign cnpr_disp_opseq_flat[0*32 +: 32] = u_core.u_core.score.retirement_buffer.partitions_0.io_dispatchOpSeq_0;
assign cnpr_disp_opseq_flat[1*32 +: 32] = u_core.u_core.score.retirement_buffer.partitions_0.io_dispatchOpSeq_1;
assign cnpr_disp_opseq_flat[2*32 +: 32] = u_core.u_core.score.retirement_buffer.partitions_0.io_dispatchOpSeq_2;
assign cnpr_disp_opseq_flat[3*32 +: 32] = u_core.u_core.score.retirement_buffer.partitions_0.io_dispatchOpSeq_3;

// -------------------------------------------------------------------------
// C041 T-11: the issue-resource gate state and the physical handshake at the
// scalar_helper_issue ingress. The gate itself is the parent's VERILATOR-only
// test logic (t11_*); everything here is that logic's real nets and the real
// Core/adapter wires. The C++ probe attributes them to the offering Context:
// cnpr_t11_offer0 is a Context 0 presentation, cnpr_t11_offer_peer another
// Context's (never in the C1 emission, whose only owner slot is 0).
// cnpr_t11_resource_ready is the per-kind accept condition of the PRESENTED
// instruction's kind (the bit the top hands the Core as ownerReady), i.e. the
// resource's readiness before the gate; cnpr_t11_adapter_ready is what the
// adapter itself outputs, which is 0 on a denied edge because it sees no
// valid. cnpr_t11_hold_left counts the window edges after this one and is
// read combinationally so the trigger edge already reports cycles-1.
// -------------------------------------------------------------------------
wire        cnpr_t11_jitter /*verilator public_flat*/;
wire        cnpr_t11_hold /*verilator public_flat*/;
wire        cnpr_t11_hold_done /*verilator public_flat*/;
wire [15:0] cnpr_t11_lfsr /*verilator public_flat*/;
wire [3:0]  cnpr_t11_deny_run /*verilator public_flat*/;
wire [31:0] cnpr_t11_hold_left /*verilator public_flat*/;
wire [31:0] cnpr_t11_cycles /*verilator public_flat*/;
wire [31:0] cnpr_t11_seed /*verilator public_flat*/;
wire [31:0] cnpr_t11_submit_fires /*verilator public_flat*/;
wire        cnpr_t11_offer0 /*verilator public_flat*/;
wire        cnpr_t11_offer_peer /*verilator public_flat*/;
wire [1:0]  cnpr_t11_kind /*verilator public_flat*/;
wire        cnpr_t11_kind_legal /*verilator public_flat*/;
wire [31:0] cnpr_t11_instr /*verilator public_flat*/;
wire [31:0] cnpr_t11_op_seq /*verilator public_flat*/;
wire [31:0] cnpr_t11_pc /*verilator public_flat*/;
wire [7:0]  cnpr_t11_subop /*verilator public_flat*/;
wire [15:0] cnpr_t11_owner_gen /*verilator public_flat*/;
wire [15:0] cnpr_t11_ctx0_gen /*verilator public_flat*/;
wire        cnpr_t11_resource_ready /*verilator public_flat*/;
wire        cnpr_t11_adapter_valid /*verilator public_flat*/;
wire        cnpr_t11_adapter_ready /*verilator public_flat*/;
wire [2:0]  cnpr_t11_rsp /*verilator public_flat*/;
wire        cnpr_t11_issue_ready /*verilator public_flat*/;
wire        cnpr_t11_accepted /*verilator public_flat*/;
wire        cnpr_t11_fault /*verilator public_flat*/;
wire [3:0]  cnpr_t11_owner_ready /*verilator public_flat*/;
wire [3:0]  cnpr_t11_owner_ready_core /*verilator public_flat*/;
wire [7:0]  cnpr_t11_owner_slot /*verilator public_flat*/;
assign cnpr_t11_jitter        = t11_pass;
assign cnpr_t11_hold          = t11_hold_window;
assign cnpr_t11_hold_done     = t11_hold_done;
assign cnpr_t11_lfsr          = t11_state;
assign cnpr_t11_deny_run      = t11_deny_run;
assign cnpr_t11_hold_left     = t11_trig ? t11_issue_ready_jitter_cycles_i - 32'd1 : t11_hold_left;
assign cnpr_t11_cycles        = t11_issue_ready_jitter_cycles_i;
assign cnpr_t11_seed          = t11_issue_ready_jitter_seed_i;
assign cnpr_t11_submit_fires  = t11_submit_fires;
assign cnpr_t11_offer0        = t11_offer0;
assign cnpr_t11_offer_peer    = nx_issue_valid && nx_owner_ctx_slot;
assign cnpr_t11_kind          = t11_kind;
assign cnpr_t11_kind_legal    = t11_kind_legal;
assign cnpr_t11_instr         = nx_instr;
assign cnpr_t11_op_seq        = nx_owner_op_seq;
assign cnpr_t11_pc            = cnpr_disp_pc_flat[0*32 +: 32];
assign cnpr_t11_subop         = nx_owner_subop;
assign cnpr_t11_owner_gen     = nx_owner_ctx_gen;
assign cnpr_t11_owner_slot    = {7'd0, nx_owner_ctx_slot};
assign cnpr_t11_ctx0_gen      = core_per_ctx_gen[0*16 +: 16];
assign cnpr_t11_resource_ready = nx_owner_ready_phys[t11_kind];
assign cnpr_t11_adapter_valid  = hx_adp_valid;
assign cnpr_t11_adapter_ready  = hx_adp_ready;
assign cnpr_t11_rsp            = nx_rsp;
assign cnpr_t11_issue_ready    = nx_issue_ready;
assign cnpr_t11_accepted       = t11_core_accepted;
assign cnpr_t11_fault          = u_core.u_core.score.dispatch.io_nexusHelper_fault;
assign cnpr_t11_owner_ready      = nx_owner_ready_phys;
assign cnpr_t11_owner_ready_core = nx_owner_ready;

// -------------------------------------------------------------------------
// architectural register storage, context bank 0 (always present).
// GPR x0 has no storage anywhere in the core (architectural constant); the
// probe deliberately exposes no x0 wire so no fabricated value can leak in.
// FPR words are the real sign/exponent/mantissa registers recombined.
// fflags/frm are the real Csr bank registers (frmShadow/frmObserve are the
// dispatch-shadow, NOT architectural, and are deliberately not tapped).
// -------------------------------------------------------------------------
// flat probe arrays [context][register]; elementwise constant-index
// continuous assignments pin every architectural register. GPR x0 has
// no storage anywhere in the core (architectural constant) and is
// deliberately never assigned: element [c][0] of cnpr_gpr_flat is a
// probe-side constant zero marker documented as such in the schema,
// never core state. FPR words are the real sign/exponent/mantissa
// registers recombined MSB-first (the IEEE-754 binary32 layout).
// fflags/frm are the real Csr bank registers (frmShadow/frmObserve
// are the dispatch shadow, NOT architectural, never tapped).
// -------------------------------------------------------------------------
wire [31:0] cnpr_gpr_flat [CONTEXT_COUNT][32] /*verilator public_flat*/;
wire [31:0] cnpr_fpr_flat [CONTEXT_COUNT][32] /*verilator public_flat*/;
wire [4:0]  cnpr_fflags_flat [CONTEXT_COUNT] /*verilator public_flat*/;
wire [2:0]  cnpr_frm_flat [CONTEXT_COUNT] /*verilator public_flat*/;
assign cnpr_gpr_flat[0][0] = 32'h0;  // probe-side constant marker, see header
assign cnpr_fpr_flat[0][0] = {u_core.u_core.score.fRegfile.banks_0.fregfile_0_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_0_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_0_mantissa};
assign cnpr_gpr_flat[0][1] = u_core.u_core.score.regfile.banks_0.regfile_1;
assign cnpr_gpr_flat[0][2] = u_core.u_core.score.regfile.banks_0.regfile_2;
assign cnpr_gpr_flat[0][3] = u_core.u_core.score.regfile.banks_0.regfile_3;
assign cnpr_gpr_flat[0][4] = u_core.u_core.score.regfile.banks_0.regfile_4;
assign cnpr_gpr_flat[0][5] = u_core.u_core.score.regfile.banks_0.regfile_5;
assign cnpr_gpr_flat[0][6] = u_core.u_core.score.regfile.banks_0.regfile_6;
assign cnpr_gpr_flat[0][7] = u_core.u_core.score.regfile.banks_0.regfile_7;
assign cnpr_gpr_flat[0][8] = u_core.u_core.score.regfile.banks_0.regfile_8;
assign cnpr_gpr_flat[0][9] = u_core.u_core.score.regfile.banks_0.regfile_9;
assign cnpr_gpr_flat[0][10] = u_core.u_core.score.regfile.banks_0.regfile_10;
assign cnpr_gpr_flat[0][11] = u_core.u_core.score.regfile.banks_0.regfile_11;
assign cnpr_gpr_flat[0][12] = u_core.u_core.score.regfile.banks_0.regfile_12;
assign cnpr_gpr_flat[0][13] = u_core.u_core.score.regfile.banks_0.regfile_13;
assign cnpr_gpr_flat[0][14] = u_core.u_core.score.regfile.banks_0.regfile_14;
assign cnpr_gpr_flat[0][15] = u_core.u_core.score.regfile.banks_0.regfile_15;
assign cnpr_gpr_flat[0][16] = u_core.u_core.score.regfile.banks_0.regfile_16;
assign cnpr_gpr_flat[0][17] = u_core.u_core.score.regfile.banks_0.regfile_17;
assign cnpr_gpr_flat[0][18] = u_core.u_core.score.regfile.banks_0.regfile_18;
assign cnpr_gpr_flat[0][19] = u_core.u_core.score.regfile.banks_0.regfile_19;
assign cnpr_gpr_flat[0][20] = u_core.u_core.score.regfile.banks_0.regfile_20;
assign cnpr_gpr_flat[0][21] = u_core.u_core.score.regfile.banks_0.regfile_21;
assign cnpr_gpr_flat[0][22] = u_core.u_core.score.regfile.banks_0.regfile_22;
assign cnpr_gpr_flat[0][23] = u_core.u_core.score.regfile.banks_0.regfile_23;
assign cnpr_gpr_flat[0][24] = u_core.u_core.score.regfile.banks_0.regfile_24;
assign cnpr_gpr_flat[0][25] = u_core.u_core.score.regfile.banks_0.regfile_25;
assign cnpr_gpr_flat[0][26] = u_core.u_core.score.regfile.banks_0.regfile_26;
assign cnpr_gpr_flat[0][27] = u_core.u_core.score.regfile.banks_0.regfile_27;
assign cnpr_gpr_flat[0][28] = u_core.u_core.score.regfile.banks_0.regfile_28;
assign cnpr_gpr_flat[0][29] = u_core.u_core.score.regfile.banks_0.regfile_29;
assign cnpr_gpr_flat[0][30] = u_core.u_core.score.regfile.banks_0.regfile_30;
assign cnpr_gpr_flat[0][31] = u_core.u_core.score.regfile.banks_0.regfile_31;
assign cnpr_fpr_flat[0][1] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_1_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_1_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_1_mantissa};
assign cnpr_fpr_flat[0][2] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_2_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_2_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_2_mantissa};
assign cnpr_fpr_flat[0][3] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_3_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_3_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_3_mantissa};
assign cnpr_fpr_flat[0][4] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_4_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_4_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_4_mantissa};
assign cnpr_fpr_flat[0][5] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_5_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_5_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_5_mantissa};
assign cnpr_fpr_flat[0][6] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_6_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_6_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_6_mantissa};
assign cnpr_fpr_flat[0][7] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_7_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_7_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_7_mantissa};
assign cnpr_fpr_flat[0][8] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_8_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_8_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_8_mantissa};
assign cnpr_fpr_flat[0][9] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_9_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_9_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_9_mantissa};
assign cnpr_fpr_flat[0][10] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_10_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_10_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_10_mantissa};
assign cnpr_fpr_flat[0][11] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_11_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_11_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_11_mantissa};
assign cnpr_fpr_flat[0][12] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_12_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_12_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_12_mantissa};
assign cnpr_fpr_flat[0][13] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_13_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_13_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_13_mantissa};
assign cnpr_fpr_flat[0][14] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_14_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_14_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_14_mantissa};
assign cnpr_fpr_flat[0][15] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_15_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_15_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_15_mantissa};
assign cnpr_fpr_flat[0][16] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_16_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_16_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_16_mantissa};
assign cnpr_fpr_flat[0][17] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_17_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_17_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_17_mantissa};
assign cnpr_fpr_flat[0][18] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_18_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_18_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_18_mantissa};
assign cnpr_fpr_flat[0][19] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_19_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_19_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_19_mantissa};
assign cnpr_fpr_flat[0][20] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_20_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_20_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_20_mantissa};
assign cnpr_fpr_flat[0][21] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_21_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_21_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_21_mantissa};
assign cnpr_fpr_flat[0][22] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_22_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_22_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_22_mantissa};
assign cnpr_fpr_flat[0][23] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_23_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_23_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_23_mantissa};
assign cnpr_fpr_flat[0][24] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_24_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_24_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_24_mantissa};
assign cnpr_fpr_flat[0][25] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_25_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_25_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_25_mantissa};
assign cnpr_fpr_flat[0][26] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_26_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_26_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_26_mantissa};
assign cnpr_fpr_flat[0][27] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_27_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_27_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_27_mantissa};
assign cnpr_fpr_flat[0][28] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_28_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_28_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_28_mantissa};
assign cnpr_fpr_flat[0][29] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_29_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_29_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_29_mantissa};
assign cnpr_fpr_flat[0][30] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_30_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_30_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_30_mantissa};
assign cnpr_fpr_flat[0][31] = {
  u_core.u_core.score.fRegfile.banks_0.fregfile_31_sign,
  u_core.u_core.score.fRegfile.banks_0.fregfile_31_exponent,
  u_core.u_core.score.fRegfile.banks_0.fregfile_31_mantissa};
assign cnpr_fflags_flat[0] = u_core.u_core.score.csr.banks_0.fflags;
assign cnpr_frm_flat[0]    = u_core.u_core.score.csr.banks_0.frm;

// The C1 emission has no second bank. Exclude its hierarchical paths before elaboration.
`ifndef NEXUS_CORE_C1
if (CONTEXT_COUNT > 1) begin : gen_cnpr_c1bank
  assign cnpr_gpr_flat[1][0] = 32'h0;  // probe-side constant marker
  assign cnpr_fpr_flat[1][0] = {u_core.u_core.score.fRegfile.banks_1.fregfile_0_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_0_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_0_mantissa};
  assign cnpr_gpr_flat[1][1] = u_core.u_core.score.regfile.banks_1.regfile_1;
  assign cnpr_gpr_flat[1][2] = u_core.u_core.score.regfile.banks_1.regfile_2;
  assign cnpr_gpr_flat[1][3] = u_core.u_core.score.regfile.banks_1.regfile_3;
  assign cnpr_gpr_flat[1][4] = u_core.u_core.score.regfile.banks_1.regfile_4;
  assign cnpr_gpr_flat[1][5] = u_core.u_core.score.regfile.banks_1.regfile_5;
  assign cnpr_gpr_flat[1][6] = u_core.u_core.score.regfile.banks_1.regfile_6;
  assign cnpr_gpr_flat[1][7] = u_core.u_core.score.regfile.banks_1.regfile_7;
  assign cnpr_gpr_flat[1][8] = u_core.u_core.score.regfile.banks_1.regfile_8;
  assign cnpr_gpr_flat[1][9] = u_core.u_core.score.regfile.banks_1.regfile_9;
  assign cnpr_gpr_flat[1][10] = u_core.u_core.score.regfile.banks_1.regfile_10;
  assign cnpr_gpr_flat[1][11] = u_core.u_core.score.regfile.banks_1.regfile_11;
  assign cnpr_gpr_flat[1][12] = u_core.u_core.score.regfile.banks_1.regfile_12;
  assign cnpr_gpr_flat[1][13] = u_core.u_core.score.regfile.banks_1.regfile_13;
  assign cnpr_gpr_flat[1][14] = u_core.u_core.score.regfile.banks_1.regfile_14;
  assign cnpr_gpr_flat[1][15] = u_core.u_core.score.regfile.banks_1.regfile_15;
  assign cnpr_gpr_flat[1][16] = u_core.u_core.score.regfile.banks_1.regfile_16;
  assign cnpr_gpr_flat[1][17] = u_core.u_core.score.regfile.banks_1.regfile_17;
  assign cnpr_gpr_flat[1][18] = u_core.u_core.score.regfile.banks_1.regfile_18;
  assign cnpr_gpr_flat[1][19] = u_core.u_core.score.regfile.banks_1.regfile_19;
  assign cnpr_gpr_flat[1][20] = u_core.u_core.score.regfile.banks_1.regfile_20;
  assign cnpr_gpr_flat[1][21] = u_core.u_core.score.regfile.banks_1.regfile_21;
  assign cnpr_gpr_flat[1][22] = u_core.u_core.score.regfile.banks_1.regfile_22;
  assign cnpr_gpr_flat[1][23] = u_core.u_core.score.regfile.banks_1.regfile_23;
  assign cnpr_gpr_flat[1][24] = u_core.u_core.score.regfile.banks_1.regfile_24;
  assign cnpr_gpr_flat[1][25] = u_core.u_core.score.regfile.banks_1.regfile_25;
  assign cnpr_gpr_flat[1][26] = u_core.u_core.score.regfile.banks_1.regfile_26;
  assign cnpr_gpr_flat[1][27] = u_core.u_core.score.regfile.banks_1.regfile_27;
  assign cnpr_gpr_flat[1][28] = u_core.u_core.score.regfile.banks_1.regfile_28;
  assign cnpr_gpr_flat[1][29] = u_core.u_core.score.regfile.banks_1.regfile_29;
  assign cnpr_gpr_flat[1][30] = u_core.u_core.score.regfile.banks_1.regfile_30;
  assign cnpr_gpr_flat[1][31] = u_core.u_core.score.regfile.banks_1.regfile_31;
  assign cnpr_fpr_flat[1][1] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_1_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_1_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_1_mantissa};
  assign cnpr_fpr_flat[1][2] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_2_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_2_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_2_mantissa};
  assign cnpr_fpr_flat[1][3] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_3_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_3_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_3_mantissa};
  assign cnpr_fpr_flat[1][4] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_4_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_4_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_4_mantissa};
  assign cnpr_fpr_flat[1][5] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_5_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_5_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_5_mantissa};
  assign cnpr_fpr_flat[1][6] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_6_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_6_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_6_mantissa};
  assign cnpr_fpr_flat[1][7] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_7_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_7_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_7_mantissa};
  assign cnpr_fpr_flat[1][8] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_8_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_8_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_8_mantissa};
  assign cnpr_fpr_flat[1][9] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_9_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_9_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_9_mantissa};
  assign cnpr_fpr_flat[1][10] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_10_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_10_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_10_mantissa};
  assign cnpr_fpr_flat[1][11] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_11_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_11_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_11_mantissa};
  assign cnpr_fpr_flat[1][12] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_12_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_12_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_12_mantissa};
  assign cnpr_fpr_flat[1][13] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_13_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_13_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_13_mantissa};
  assign cnpr_fpr_flat[1][14] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_14_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_14_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_14_mantissa};
  assign cnpr_fpr_flat[1][15] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_15_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_15_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_15_mantissa};
  assign cnpr_fpr_flat[1][16] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_16_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_16_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_16_mantissa};
  assign cnpr_fpr_flat[1][17] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_17_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_17_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_17_mantissa};
  assign cnpr_fpr_flat[1][18] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_18_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_18_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_18_mantissa};
  assign cnpr_fpr_flat[1][19] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_19_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_19_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_19_mantissa};
  assign cnpr_fpr_flat[1][20] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_20_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_20_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_20_mantissa};
  assign cnpr_fpr_flat[1][21] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_21_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_21_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_21_mantissa};
  assign cnpr_fpr_flat[1][22] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_22_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_22_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_22_mantissa};
  assign cnpr_fpr_flat[1][23] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_23_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_23_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_23_mantissa};
  assign cnpr_fpr_flat[1][24] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_24_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_24_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_24_mantissa};
  assign cnpr_fpr_flat[1][25] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_25_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_25_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_25_mantissa};
  assign cnpr_fpr_flat[1][26] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_26_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_26_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_26_mantissa};
  assign cnpr_fpr_flat[1][27] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_27_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_27_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_27_mantissa};
  assign cnpr_fpr_flat[1][28] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_28_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_28_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_28_mantissa};
  assign cnpr_fpr_flat[1][29] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_29_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_29_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_29_mantissa};
  assign cnpr_fpr_flat[1][30] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_30_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_30_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_30_mantissa};
  assign cnpr_fpr_flat[1][31] = {
    u_core.u_core.score.fRegfile.banks_1.fregfile_31_sign,
    u_core.u_core.score.fRegfile.banks_1.fregfile_31_exponent,
    u_core.u_core.score.fRegfile.banks_1.fregfile_31_mantissa};
  assign cnpr_fflags_flat[1] = u_core.u_core.score.csr.banks_1.fflags;
  assign cnpr_frm_flat[1]    = u_core.u_core.score.csr.banks_1.frm;
end
`endif


`ifdef CN_VME_NATIVE
// -------------------------------------------------------------------------
// C053 R2 passive VME region/lease/mode/output probe taps (read-only).
// Every wire taps a real internal handshake of u_vme_engine.u_lease,
// u_vme_engine.u_mode, or top-level output visibility — never synthesized
// from retirement records and zero functional perturbation.
// -------------------------------------------------------------------------
wire [CONTEXT_COUNT-1:0]      cnpr_vme_e1_req /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_e1_grant /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_e1_park /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_wake_pulse /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_e2_accept /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_op_settle /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_decl_wr /*verilator public_flat*/;
wire [CONTEXT_COUNT*3-1:0]    cnpr_vme_decl_kind_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*8-1:0]    cnpr_vme_decl_cid_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_end_accept /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_state_free /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_rdone_valid /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_rdone_ack /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_fail_valid /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_fail_ack /*verilator public_flat*/;
wire [CONTEXT_COUNT*3-1:0]    cnpr_vme_lease_phase_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*64-1:0]   cnpr_vme_region_id_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*16-1:0]   cnpr_vme_ctx_gen_flat /*verilator public_flat*/;
wire                          cnpr_vme_inst_busy /*verilator public_flat*/;
wire [7:0]                    cnpr_vme_inst_owner /*verilator public_flat*/;
wire [63:0]                   cnpr_vme_inst_region_id /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_df_fault_pulse /*verilator public_flat*/;
wire [CONTEXT_COUNT*6-1:0]    cnpr_vme_df_fault_code_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*4-1:0]    cnpr_vme_df_fault_group_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*32-1:0]   cnpr_vme_df_fault_op_seq_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT*4-1:0]    cnpr_vme_df_mode_state_flat /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_final_store_visible /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0]      cnpr_vme_mv_output_ready /*verilator public_flat*/;

assign cnpr_vme_e1_req             = u_vme_engine.u_lease.e1_req_valid_i;
assign cnpr_vme_e1_grant           = u_vme_engine.u_lease.e1_grant_o;
assign cnpr_vme_e1_park            = u_vme_engine.u_lease.e1_park_o;
assign cnpr_vme_wake_pulse         = u_vme_engine.u_lease.wake_pulse_o;
assign cnpr_vme_e2_accept          = u_vme_engine.u_lease.e2_accept_valid_i;
assign cnpr_vme_op_settle          = u_vme_engine.u_lease.op_settle_valid_i;
assign cnpr_vme_decl_wr            = u_vme_engine.u_lease.decl_wr_valid_i;
assign cnpr_vme_end_accept         = u_vme_engine.u_lease.end_accept_i;
assign cnpr_vme_state_free         = u_vme_engine.u_lease.state_free_i;
assign cnpr_vme_rdone_valid        = u_vme_engine.u_lease.w6_region_done_valid_o;
assign cnpr_vme_rdone_ack          = u_vme_engine.u_lease.w6_region_done_ack_i;
assign cnpr_vme_fail_valid         = u_vme_engine.u_lease.w6_fail_term_valid_o;
assign cnpr_vme_fail_ack           = u_vme_engine.u_lease.w6_fail_term_ack_i;
assign cnpr_vme_ctx_gen_flat       = core_per_ctx_gen;
assign cnpr_vme_inst_busy          = u_vme_engine.u_lease.inst_busy_o[0];
assign cnpr_vme_inst_owner         = 8'(u_vme_engine.u_lease.inst_owner_o[0]);
assign cnpr_vme_inst_region_id     = u_vme_engine.u_lease.inst_region_id_o[0];
assign cnpr_vme_df_fault_pulse     = native_df_fault_pulse;
assign cnpr_vme_final_store_visible = final_store_visible_q;
assign cnpr_vme_mv_output_ready    = mv_output_ready;
for (genvar vc = 0; vc < CONTEXT_COUNT; vc++) begin : g_probe_vme_region
  assign cnpr_vme_decl_kind_flat[vc*3 +: 3]       = u_vme_engine.u_lease.decl_wr_kind_i[vc];
  assign cnpr_vme_decl_cid_flat[vc*8 +: 8]        = u_vme_engine.u_lease.decl_wr_chain_id_i[vc];
  assign cnpr_vme_lease_phase_flat[vc*3 +: 3]     = u_vme_engine.u_lease.phase_o[vc];
  assign cnpr_vme_region_id_flat[vc*64 +: 64]     = u_vme_engine.u_lease.ctx_region_id_o[vc];
  assign cnpr_vme_df_fault_code_flat[vc*6 +: 6]   = native_df_fault_code[vc];
  assign cnpr_vme_df_fault_group_flat[vc*4 +: 4]  = native_df_fault_group[vc];
  assign cnpr_vme_df_fault_op_seq_flat[vc*32 +: 32] = native_df_fault_op_seq[vc];
  assign cnpr_vme_df_mode_state_flat[vc*4 +: 4]   = u_vme_engine.df_mode_state[vc];
end
`endif

// fixed build facts as wires (the C++ probe reads them rather than guessing).
wire [63:0] cnpr_tile_id /*verilator public_flat*/;
wire [63:0] cnpr_context_count /*verilator public_flat*/;
assign cnpr_tile_id       = TILE_ID;
assign cnpr_context_count = 64'(CONTEXT_COUNT);
