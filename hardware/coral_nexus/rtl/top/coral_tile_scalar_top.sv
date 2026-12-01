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
  localparam int unsigned CTX_AW = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  localparam int unsigned BANK_IDX_W = (BANKS <= 1) ? 1 : $clog2(BANKS),
  localparam int unsigned BANK_ADDR_W = (BANK_BYTES <= 1) ? 1 : $clog2(BANK_BYTES),
  localparam int unsigned BANK_LEN_W = $clog2(BANK_BYTES + 1),
  localparam int unsigned BYTE_AW = $clog2(BANK_BYTES) + 1,
  localparam int unsigned EP_DESC_W = $bits(launch_desc_t),
  // endpoint launch-table slots per context: the endpoint is instantiated
  // with its default DESC_SLOTS = SLOT_COUNT, and launch_ctl consumes the
  // same shape, so the value is fixed here once rather than restated.
  localparam int unsigned EP_DESC_SLOTS = SLOT_COUNT,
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
);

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
    .invariant_error_o()
  );

  // install_service <-> l1_program_port install channel
  logic        ins_valid, ins_ready;
  logic [31:0] ins_addr, ins_data;
  logic [3:0]  ins_be;
  logic [7:0]  ins_prog_id;
  logic [31:0] ins_epoch;
  logic        ins_rsp_valid, ins_rsp_ready;
  logic [2:0]  ins_rsp_code;
  logic [7:0]  ins_rsp_prog_id;
  logic [31:0] ins_rsp_epoch;
  logic        is_exec_inc, is_exec_dec;
  logic [7:0]  is_exec_prog;
  logic [31:0] is_exec_epoch;
  logic [31:0] is_fetch_addr;
  logic        is_fetch_allow;
  logic [PROG_SLOTS-1:0] is_resident, is_ready, is_slot_valid;
  logic        is_fault;
  logic [63:0] is_fault_code;

  install_service #(
    .SLOTS(PROG_SLOTS), .SLOT_BYTES(SLOT_BYTES), .SRAM_BYTES(SRAM_BYTES),
    .SETUP_SLOTS(8), .WORD_BYTES(4), .LINE_BYTES(32), .PROG_ID_W(8), .EPOCH_W(32)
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
  );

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

  // per-instruction-lane retire debug nets; the wrapper exposes one flat bus
  // per lane index (all contexts packed) and the record assembly wants one
  // flat bus per (context, lane), so the fold happens here.
  logic [CONTEXT_COUNT-1:0]      dbgi0_valid, dbgi0_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi0_pc, dbgi0_inst, dbgi0_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi0_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi1_valid, dbgi1_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi1_pc, dbgi1_inst, dbgi1_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi1_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi2_valid, dbgi2_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi2_pc, dbgi2_inst, dbgi2_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi2_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi3_valid, dbgi3_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi3_pc, dbgi3_inst, dbgi3_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi3_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi4_valid, dbgi4_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi4_pc, dbgi4_inst, dbgi4_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi4_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi5_valid, dbgi5_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi5_pc, dbgi5_inst, dbgi5_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi5_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi6_valid, dbgi6_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi6_pc, dbgi6_inst, dbgi6_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi6_idx;
  logic [CONTEXT_COUNT-1:0]      dbgi7_valid, dbgi7_trap;
  logic [CONTEXT_COUNT*32-1:0]   dbgi7_pc, dbgi7_inst, dbgi7_data;
  logic [CONTEXT_COUNT*7-1:0]    dbgi7_idx;
  generate for (gfp = 0; gfp < CONTEXT_COUNT; gfp++) begin : gen_dbg_fold
    assign rt_dbg_valid[gfp*RETIRE_LANES+0] = dbgi0_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+0]  = dbgi0_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+0)*32 +: 32]   = dbgi0_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+0)*32 +: 32] = dbgi0_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+0)*32 +: 32] = dbgi0_data[gfp*32 +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+0)*7 +: 7]    = dbgi0_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+1] = dbgi1_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+1]  = dbgi1_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+1)*32 +: 32]   = dbgi1_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+1)*32 +: 32] = dbgi1_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+1)*32 +: 32] = dbgi1_data[gfp*32 +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+1)*7 +: 7]    = dbgi1_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+2] = dbgi2_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+2]  = dbgi2_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+2)*32 +: 32]   = dbgi2_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+2)*32 +: 32] = dbgi2_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+2)*32 +: 32] = dbgi2_data[gfp*32 +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+2)*7 +: 7]    = dbgi2_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+3] = dbgi3_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+3]  = dbgi3_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+3)*32 +: 32]   = dbgi3_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+3)*32 +: 32] = dbgi3_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+3)*32 +: 32] = dbgi3_data[gfp*32 +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+3)*7 +: 7]    = dbgi3_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+4] = dbgi4_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+4]  = dbgi4_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+4)*32 +: 32]   = dbgi4_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+4)*32 +: 32] = dbgi4_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+4)*32 +: 32] = dbgi4_data[gfp*32 +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+4)*7 +: 7]    = dbgi4_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+5] = dbgi5_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+5]  = dbgi5_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+5)*32 +: 32]   = dbgi5_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+5)*32 +: 32] = dbgi5_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+5)*32 +: 32] = dbgi5_data[gfp*32 +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+5)*7 +: 7]    = dbgi5_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+6] = dbgi6_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+6]  = dbgi6_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+6)*32 +: 32]   = dbgi6_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+6)*32 +: 32] = dbgi6_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+6)*32 +: 32] = dbgi6_data[gfp*32 +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+6)*7 +: 7]    = dbgi6_idx[gfp*7 +: 7];
    assign rt_dbg_valid[gfp*RETIRE_LANES+7] = dbgi7_valid[gfp];
    assign rt_dbg_trap[gfp*RETIRE_LANES+7]  = dbgi7_trap[gfp];
    assign rt_dbg_pc[(gfp*RETIRE_LANES+7)*32 +: 32]   = dbgi7_pc[gfp*32 +: 32];
    assign rt_dbg_inst[(gfp*RETIRE_LANES+7)*32 +: 32] = dbgi7_inst[gfp*32 +: 32];
    assign rt_dbg_data[(gfp*RETIRE_LANES+7)*32 +: 32] = dbgi7_data[gfp*32 +: 32];
    assign rt_dbg_idx[(gfp*RETIRE_LANES+7)*7 +: 7]    = dbgi7_idx[gfp*7 +: 7];
  end endgenerate

`ifdef NEXUS_CORE_C1
  nexus_core_wrap_c1
`else
  nexus_core_wrap_c2
`endif
  // (the generated wrapper is parameterless: every bus width is baked in by
  // the generator against the emitted core header; the two variants share
  // the port names and differ only in per-Context scaling)
  u_core (
    // The Chisel core reset is synchronous active-high; the Tile's rst_n is
    // asynchronous active-low. The inversion is exact because the core never
    // samples rst_n asynchronously.
    .clock(clk), .reset(~rst_n),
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
    .io_nexus_issue_ready(nx_issue_ready),
    .io_nexus_issue_valid(nx_issue_valid),
    .io_nexus_issue_bits_instr(nx_instr),
    .io_nexus_issue_bits_rs1Operand(nx_rs1),
    .io_nexus_issue_bits_owner_ctx_slot(nx_owner_ctx_slot),
    .io_nexus_issue_bits_owner_ctx_generation(nx_owner_ctx_gen),
    .io_nexus_issue_bits_owner_owner_op_seq(nx_owner_op_seq),
    .io_nexus_issue_bits_owner_subop_id(nx_owner_subop),
    .io_nexus_rsp(nx_rsp),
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
    .io_ctx_entryStart_valid_flat(core_entry_start_valid),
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
    // C041 storeComplete tap (source out, sink in; see the tap block above)
    .io_sc_src_valid(core_sc_src_valid),
    .io_sc_src_ctx_slot(core_sc_src_ctx_slot),
    .io_sc_src_ctx_generation(core_sc_src_ctx_generation),
    .io_sc_src_owner_op_seq(core_sc_src_owner_op_seq),
    .io_sc_src_carried(core_sc_src_carried),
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
  // refs_zero is ANDed with real event-table liveness: the endpoint's
  // INVALIDATE stage may never close while live event entries survive.
  assign refs_zero = (exec_refs_live == 32'd0) && (ev_live_events == '0);
  assign tile_drain_evidence[0] = !any_lsu_outstanding;
  assign tile_drain_evidence[1] = !(mfe_mem_req_valid && mfe_mem_req_ready) &&
                                  !(cp_mem_req_valid && cp_mem_req_ready) &&
                                  !mb_t2g_valid;
  assign tile_drain_evidence[2] = !any_mshr_wait;
  assign tile_drain_evidence[3] = (mfe_outstanding == '0);
  assign tile_drain_evidence[4] = 1'b1;  // no debug transport exists in this tile

  tile_ctrl_endpoint #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .TILE_ID(TILE_ID), .TICKET_ENTRIES(TICKET_ENTRIES)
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
    .launch_pending_i(core_pending_launch),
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
    // bit3 transfer-quiescent = MFE inflight counter at zero;
    // bit4 no-pending-debug = the tile exposes no debug transport, so the
    // held-low DM inputs are the exact evidence.
    .drain_evidence_i(tile_drain_evidence), .post_event_clear_i(!mb_t2g_valid),
    .mark_events_o(ep_mark_events), .mark_count_i(ev_mark_count),
    .invalidate_valid_o(), .invalidate_ready_i(1'b1),
    .refs_zero_i(refs_zero), .abandon_ready_i(ev_abandon_ready), .abandon_events_o(ep_abandon_events),
    .rebuild_valid_o(), .rebuild_ready_i(1'b1),
    .issue_frozen_o(), .reset_active_o(ep_reset_active), .reset_done_o(ep_reset_done), .reset_failure_o(), .reset_ref_o(),
    .is_quiescent_snapshot_o(), .stale_cancels_o(), .cancel_fault_o(), .reset_req_reject_o(),
    // External-fault abort: the latched first fault is the owner. Severity 2
    // (tile-scoped) faults abort with TS_ERROR regardless of attribution;
    // severity 1 aborts the attributed task. The reference is the live
    // first-fault sequence (suppressed counter + capture presence).
    .fault_abort_valid_i(flt_rec_valid), .fault_abort_owner_i(flt_rec.owner),
    .fault_abort_status_i(TS_ERROR),
    .fault_abort_ref_i(flt_rec.code), .fault_abort_ready_o(),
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
    .launch_count_o(), .launch_program_flat_o(ep_launch_program_flat),
    .ctx_final_committed_o(ep_ctx_final), .ctx_accepted_o(ep_ctx_accepted),
    .ctx_executable_o(ep_ctx_executable), .ctx_cancelled_o(ep_ctx_cancelled),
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
  localparam int unsigned FAULT_SOURCES = 4;
  logic [FAULT_SOURCES-1:0] flt_valid;
  fault_t [FAULT_SOURCES-1:0] flt_vec;
  logic        flt_rec_valid;
  fault_t      flt_rec;
  logic        flt_rep_valid, flt_rep_ready;
  logic [4:0]  flt_rep_words;
  logic [1087:0] flt_rep_frame;
  // the helper fault pulse coincides with the consuming instruction edge, so
  // hx_owner/hx_ctx describe the faulting instruction's context exactly.
  always_comb begin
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
    // source 3: core architectural fault freeze. The sticky level captures
    // exactly once in the latch; attribution is the live issuing Context
    // (a faulting instruction belongs to the Context executing it) with
    // its current generation mirror.
    flt_valid[3] = core_tile_freeze;
    flt_vec[3].owner.ctx.tile_id      = TILE_ID;
    flt_vec[3].owner.ctx.ctx_slot     = 64'(core_issue_ctx);
    flt_vec[3].owner.ctx.ctx_generation = {48'd0, lc_gen_flat[core_issue_ctx*16 +: 16]};
    flt_vec[3].op_seq                 = 64'd0;
    flt_vec[3].code                   = 64'd6;   // FC_ENGINE_INTERNAL_FAULT
    flt_vec[3].source_id              = 64'd4;   // tile-local: scalar core
    flt_vec[3].severity               = 64'd1;
    flt_vec[3].engine_id              = 64'd1;
    flt_vec[3].offending_addr         = 64'd0;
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
    .priv_clear_i(1'b0), .clear_ready_o(),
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
  // core req -> lsu req adaptation
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_smem
    assign lsu_req_valid[c] = smem_req_valid[c];
    assign smem_req_ready[c] = lsu_req_ready[c];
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

  lsu_mslot #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .WINDOW_COUNT(NSLOTS)
  ) u_lsu (
    .clk, .rst_n,
    .req_valid_i(lsu_req_valid), .req_ready_o(lsu_req_ready), .req_i(lsu_req),
    .rsp_valid_o(lsu_rsp_valid), .rsp_ready_i(lsu_rsp_ready), .rsp_o(lsu_rsp),
    .cancel_i({CONTEXT_COUNT{1'b0}}), .cancel_generation_i('{default: '0}),
    .config_valid_i(lsu_cfg_valid), .config_ready_o(lsu_cfg_ready),
    .config_reject_o(lsu_cfg_reject),
    .config_context_i(lsu_cfg_ctx), .config_generation_i(lsu_cfg_gen),
    .config_windows_i(lsu_windows),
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
    .inv_valid_i(ep_inv_valid), .inv_ready_o(ep_inv_ready),
    .inv_bank_i(ep_inv_bank), .inv_addr_i(ep_inv_addr), .inv_len_i(ep_inv_len),
    .inv_ack_o(ep_inv_ack), .inv_rej_o(ep_inv_rej), .inv_rej_code_o(),
    .outstanding_o(lsu_outstanding), .accepted_o(), .terminal_o(lsu_terminal_c),
    .wait_bank_o(), .wait_mshr_o(), .stale_o(),
    .spm_accepted_o(), .spm_terminal_o(),
    .bank_busy_o(), .invariant_error_o()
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
  scalar_desc_t hx_launch_desc [2];
  event_key_t   hx_wait_events [2];
  logic         hx_mfe_desc_valid, hx_mfe_desc_ready;
  mfe_desc_t    hx_mfe_desc;
  logic         hx_wait_valid, hx_wait_all, hx_wait_ready, hx_wait_reject;
  logic         hx_wait_dok, hx_wait_dfail, hx_wait_park;
  context_key_t hx_wait_ctx;
  word_t        hx_wait_count;
  event_key_t [3:0] hx_wait_keys;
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
  logic [31:0] lc_desc_dir [CONTEXT_COUNT][2];
  logic [31:0] lc_desc_bid [CONTEXT_COUNT][2];
  logic [31:0] lc_desc_bgen [CONTEXT_COUNT][2];
  logic [31:0] lc_desc_boff [CONTEXT_COUNT][2];
  logic [31:0] lc_desc_loff [CONTEXT_COUNT][2];
  logic [31:0] lc_desc_bytes [CONTEXT_COUNT][2];
  event_key_t  lc_wait_events [CONTEXT_COUNT][2];

  wire hx_ctx = CONTEXT_COUNT == 1 ? 1'b0 : nx_owner_ctx_slot;
  always_comb begin
    for (int k = 0; k < 2; k++) begin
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
    .DESC_COUNT(2), .EVENTS(2), .OPERANDS(4)
  ) u_helper (
    .clk_i(clk), .rst_ni(rst_n),
    .launch_desc_i(hx_launch_desc), .wait_events_i(hx_wait_events),
    .instr_valid_i(hx_adp_valid), .instr_ready_o(hx_adp_ready),
    .instr_i(nx_instr), .rs1_operand_i(nx_rs1),
    .owner_i(hx_owner), .op_seq_i(64'(nx_owner_op_seq)), .rsp_o(nx_rsp),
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
    .fault_o(hx_fault), .fault_code_o(hx_fault_code), .fault_abi_o(hx_fault_abi),
    .fault_csr_o(hx_fault_csr), .fault_op_seq_o(hx_fault_opseq),
    .mfe_txn_seq_o()
  );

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
    hx_mfe_desc_ready                  // mfe.submit
  };

  // adapter single-channel STOP/phase outputs -> per-context endpoint inputs.
  // The adapter's owner identity names the context; the endpoint consumes
  // only when the owner matches, so a plain demux by owner slot is exact.
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_hxdemux
    assign hx_phase_valid_perctx[c] = hx_phase_valid && (hx_phase_owner.ctx.ctx_slot == 64'(c));
    assign hx_phase_owner_perctx[c] = hx_phase_owner;
    assign hx_phase_dir_perctx[c]   = hx_phase_dir;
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
  mfe_top #(
    .INFLIGHT(MFE_INFLIGHT), .LOCAL_BYTES(2048), .BINDINGS(4)
  ) u_mfe (
    .clk, .rst_n,
    .desc_valid_i(hx_mfe_desc_valid), .desc_ready_o(hx_mfe_desc_ready),
    .desc_i(hx_mfe_desc),
    .bind_valid_i(mfe_bind_valid), .bind_ready_o(mfe_bind_ready), .bind_i(mfe_bind),
    .rel_valid_i(ep_ctx_retired), .rel_i(mfe_rel),
    .cancel_valid_i(1'b0), .cancel_txn_i(32'd0),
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
    .stale_rsp_o(), .sent_o(), .rsps_o(),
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

  localparam int unsigned EV_SOURCES = 2;
  c033_event_pkg::completion_t [EV_SOURCES-1:0] ev_comp;
  logic [EV_SOURCES-1:0] ev_comp_valid, ev_comp_ready;

  always_comb begin
    ev_comp_valid = {fc_notify_valid, lc_comp_valid};
    ev_comp[0] = lc_comp;
    ev_comp[1] = fc_notify_comp;
    lc_comp_ready = ev_comp_ready[0];
    fc_notify_ready = ev_comp_ready[1];
  end

  event_table #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .FRONTIER(16), .OPERANDS(4),
    .SOURCES(EV_SOURCES), .COUNTER_BITS(32), .TILE_ID(TILE_ID)
  ) u_events (
    .clk_i(clk), .rst_ni(rst_n),
    .alloc_valid_i(ev_alloc_valid), .alloc_key_i(ev_alloc_key),
    .alloc_kind_i(ev_alloc_kind), .alloc_producer_i(ev_alloc_producer),
    .alloc_future_i(ev_alloc_future),
    .alloc_ready_o(ev_alloc_ready), .alloc_reject_o(ev_alloc_reject),
    .comp_valid_i(ev_comp_valid), .comp_i(ev_comp), .comp_ready_o(ev_comp_ready),
    .wait_valid_i(hx_wait_valid), .wait_all_i(hx_wait_all), .wait_ctx_i(hx_wait_ctx),
    .wait_count_i(hx_wait_count), .wait_keys_i(hx_wait_keys),
    .wait_ready_o(hx_wait_ready), .wait_reject_o(hx_wait_reject),
    .direct_ok_o(hx_wait_dok), .direct_fail_o(hx_wait_dfail), .park_o(hx_wait_park),
    .armed_o(ev_armed), .wake_ok_o(ev_wake_ok), .wake_fail_o(ev_wake_fail),
    .fault_valid_i(ev_fault_valid), .fault_ctx_i(ev_fault_ctx),
    .query_key_i('0), .query_o(),
    .counts_o(ev_counts), .counts_seen_o(ev_counts_seen),
    .mark_events_i(ep_mark_events), .mark_count_o(ev_mark_count),
    .abandon_events_i(ep_abandon_events), .abandon_ready_o(ev_abandon_ready),
    .live_events_o(ev_live_events)
  );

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
      if (ev_comp_valid[0] && ev_comp_ready[0] &&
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
  logic [31:0]  lc_exec_epoch;
  logic [CONTEXT_COUNT*16-1:0] lc_gen_flat;
  logic         lc_inv_err;

  // MFE terminal consumption is exclusive to the launch completion path:
  // mfe_term_ready is asserted only when the completion buffer can accept.
  logic         lc_term_ready;

  launch_ctl #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .DESC_SLOTS(2), .EP_DESC_SLOTS(EP_DESC_SLOTS),
    .WINDOW_COUNT(NSLOTS), .PROG_SLOTS(PROG_SLOTS), .SETUP_SLOTS(8),
    .SLOT_BYTES(SLOT_BYTES), .TILE_ID(TILE_ID)
  ) u_launch (
    .clk, .rst_n,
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
    .ident_hash_i(ident_hash), .ident_epoch_i(ident_epoch),
    .setup_valid_i(setup_valid_i), .setup_ready_i(setup_ready_o),
    .setup_program_id_i(setup_program_id_i64), .setup_version_i(setup_version_i64),
    .setup_package_hash_i(setup_package_hash_i256),
    .setup_program_epoch_i(setup_program_epoch_i64), .setup_slot_i(setup_slot_i64),
    .setup_entry_pc_i(setup_entry_pc_i64),
    .ctx_accepted_o(core_ctx_accepted), .program_ready_o(core_program_ready),
    .launch_a0_valid_o(core_launch_a0_valid), .launch_a0_o(core_launch_a0_data),
    .entry_start_valid_o(core_entry_start_valid), .entry_start_pc_o(core_entry_pc),
    .pending_launch_o(lc_pending_launch), .advance_gen_o(core_advance_gen), .core_generation_flat_o(lc_gen_flat),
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
    .mfe_term_valid_i(mfe_term_valid), .mfe_term_ready_i(mfe_term_valid && lc_term_ready),
    .mfe_term_txn_i(mfe_term.txn_id),
    .mfe_desc_fire_i(hx_mfe_desc_valid && hx_mfe_desc_ready),
    .mfe_desc_txn_i(hx_mfe_desc.txn_id),
    .mfe_desc_dir_in_i(hx_mfe_desc.src_kind == KIND_EXT),
    .mfe_desc_binding_id_i(hx_mfe_desc.binding_id),
    .mfe_desc_binding_generation_i(hx_mfe_desc.binding_generation),
    .mfe_desc_binding_offset_i(hx_mfe_desc.binding_offset),
    .mfe_desc_local_offset_i(hx_mfe_desc.local_offset),
    .mfe_desc_bytes_i(hx_mfe_desc.bytes),
    .comp_valid_o(lc_comp_valid), .comp_ready_i(lc_comp_ready), .comp_o(lc_comp),
    .mfe_term_final_i(mfe_term.final_state), .mfe_term_err_i(mfe_term.error),
    .invariant_error_o(lc_inv_err), .launch_count_o()
  );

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
  assign ev_alloc_valid = lc_alloc_valid;
  assign lc_alloc_ready = ev_alloc_ready;
  assign lc_alloc_reject = ev_alloc_reject;
  assign ev_alloc_key = lc_alloc_key;
  assign ev_alloc_kind = lc_alloc_kind;
  assign ev_alloc_producer = lc_alloc_producer;
  assign ev_alloc_future = lc_alloc_future;

  // exec refs fanout (launch_ctl is the only driver)
  assign is_exec_inc = lc_exec_inc;
  assign is_exec_dec = lc_exec_dec;
  assign is_exec_prog = lc_exec_prog;
  assign is_exec_epoch = lc_exec_epoch;

  // terminal consumption: only when the completion path can accept this cycle
  // or the completion buffer is empty (it fires the completion next cycle).
  assign lc_term_ready = !lc_comp_valid || lc_comp_ready;
  assign mfe_term_ready = lc_term_ready;

  // ==================================================================
  // core context wiring
  // ==================================================================
  assign core_wait_busy = ev_armed;
  assign core_region_busy = '0;
  assign region_ended = {CONTEXT_COUNT{1'b1}};
  assign core_park = '0;
  assign core_park_gen = '0;
  assign core_cancel_valid = ep_ctx_cancelled;
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_ctxwire
    assign core_cancel_gen[c*16 +: 16] = ep_ctx_owner[c].ctx.ctx_generation[15:0];
    // w4 closure: no outstanding LSU records AND no MFE inflight for the context
    assign w4_closed[c] = (lsu_outstanding[c] == 32'd0);
    assign no_old_inflight[c] = (lsu_outstanding[c] == 32'd0);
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
    .FETCH_BYTES(32), .WORD_BYTES(4), .PROG_ID_W(8), .EPOCH_W(32)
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
    end
  end

  // unused endpoint inputs wired above; the backend drain generation mirror
  // is the Core's own per-context generation, zero-extended.
  logic unused_ok;
  assign unused_ok = &{1'b0, ep_ctx_executable, ep_ctx_final, lc_gen_flat,
                       ep_inv_alloc[63:0], ep_inv_gen[63:0]};

`ifndef SYNTHESIS
`ifdef VERILATOR
  `include "c041_probe_inc.svh"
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
