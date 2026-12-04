// tb_vme_policy.sv — C045 (W3-03) End-to-end Loader -> C039 install_service ->
// vme_policy_store -> vme_decl_front -> RvvCore mode/transition policy testbench.
//
// Consumes `c045_loader_bundle.svh` generated directly by Python Loader +
// `ProgramService` / `TrustedVmeProgramSetup` (`pipeline_validator/package/loader.py`,
// `vme_policy.py`, `cosim/program_service.py`) — zero hand-copied policy tables or hashes.
//
// Instantiates REAL production hardware across the entire install & execution chain:
//   * Reusable `vme_program_policy_adapter` encapsulating:
//       - C040e `program_bridge`
//       - C039  `install_service` (real SHA-256 over staged ELF bytes + C030 commit)
//       - C030  `l1_program_port`
//       - C045  `vme_policy_store`
//       - C045  `vme_decl_front`
//   * Post-0302 `RvvCore` (`ZVT_ON` + `ZVE32F_ON`, `mode_policy_reject_i` live)
`timescale 1ns/1ps

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_vme_policy;
  import c034_reset_pkg::*;
  import vme_policy_pkg::*;
  import vme_region_pkg::*;

  `include "cn_offsets.svh"
  `include "c045_loader_bundle.svh"

  localparam int unsigned CTX        = 2;
  localparam int unsigned CTX_BITS   = 1;
  localparam int unsigned N          = 4;
  localparam int unsigned SLOTS      = 2;
  localparam int unsigned SLOT_BYTES = 4096;
  localparam int unsigned SRAM_BYTES = 8192;

  logic clk   = 1'b0;
  logic rst_n = 1'b0;
  always #5 clk = ~clk;

  initial begin
    #20_000_000;
    $fatal(1, "C045_ASSERT tb_vme_policy watchdog");
  end

  // =========================================================================
  // 1. Signals for reusable vme_program_policy_adapter
  // =========================================================================
  logic          pb_g2t_valid = 1'b0, pb_g2t_ready;
  logic [4:0]    pb_g2t_words = '0;
  logic [1087:0] pb_g2t_frame = '0;
  logic          pb_t2g_valid, pb_t2g_ready = 1'b1;
  logic [4:0]    pb_t2g_words;
  logic [1087:0] pb_t2g_frame;
  logic          pb_hnd_valid;
  logic [63:0]   pb_hnd;
  logic          pb_inv_err;

  logic         setup_valid = 1'b0, setup_ready;
  logic [63:0]  setup_pid = '0, setup_ver = '0, setup_epoch = '0;
  logic [63:0]  setup_slot = '0, setup_base = '0, setup_len = '0;
  logic [255:0] setup_pkg = '0, setup_digest = '0;

  logic [SLOTS-1:0] is_resident, is_ready, is_slot_valid;
  logic             is_fault, is_fault_seen;
  logic [63:0]      is_fault_code;

  logic        fet_valid [CTX];
  logic        fet_ready [CTX];
  logic [56:0] fet_key   [CTX];
  logic [31:0] fet_addr  [CTX];
  logic [7:0]  fet_len   [CTX];
  always_comb begin
    for (int c = 0; c < CTX; c++) begin
      fet_valid[c] = 1'b0;
      fet_key[c]   = '0;
      fet_addr[c]  = '0;
      fet_len[c]   = '0;
    end
  end

  logic         pol_load_valid = 1'b0, pol_load_ready;
  logic [63:0]  pol_load_pid = '0, pol_load_ver = '0, pol_load_epoch = '0, pol_load_slot = '0;
  logic [255:0] pol_load_hash = '0;
  logic [63:0]  pol_load_word = '0;

  logic [CTX-1:0]      ctx_slot_valid = '0;
  logic [CTX-1:0][0:0] ctx_slot = '0;
  logic [SLOTS-1:0]    slot_pol_active, slot_is_vme, pol_missing_fault;
  logic                pol_load_fault;
  logic [31:0]         pmu_pol_inst_cnt, pmu_pol_inv_cnt;

  // =========================================================================
  // 2. REAL post-0302 RvvCore <-> reusable vme_program_policy_adapter
  // =========================================================================
  logic [CTX_BITS-1:0]           ctx_select = '0;
  logic [CTX-1:0]                ctx_reset = '0;
  logic [CTX-1:0]                ctx_flush = '0;
  logic [CTX-1:0]                ctx_cancel = '0;
  logic [CTX-1:0][63:0]          ctx_gen_64 = '{64'd1, 64'd1};
  logic [CTX-1:0][15:0]          ctx_gen_16;
  always_comb for (int c = 0; c < CTX; c++) ctx_gen_16[c] = ctx_gen_64[c][15:0];

  logic [2:0]                    frm = 3'd0;
  logic [N-1:0]                  inst_valid = '0;
  RVVInstruction [N-1:0]         inst_data;
  logic [N-1:0]                  inst_ready;
  logic [(2*N)-1:0]              reg_read_valid;
  logic [(2*N)-1:0][31:0]        reg_read_data;
  logic [N-1:0][31:0]            freg_read_data;
  logic [N-1:0][31:0]            next_rs1 = '0, next_rs2 = '0, next_fs1 = '0;

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      reg_read_valid <= '0;
      reg_read_data  <= '0;
      freg_read_data <= '0;
    end else begin
      for (int i = 0; i < N; i++) begin
        reg_read_valid[2*i]     <= 1'b1;
        reg_read_valid[2*i + 1] <= 1'b1;
        reg_read_data[2*i]      <= next_rs1[i];
        reg_read_data[2*i + 1]  <= next_rs2[i];
        freg_read_data[i]       <= next_fs1[i];
      end
    end
  end

  logic                          trap_valid_o;
  RVVInstruction                 trap_data_o;
  logic [2:0]                    trap_reason_o;
  logic [CTX-1:0][4:0]           cn_ctx_fflags_o;
  logic [CTX-1:0]                cn_ctx_vxsat_o;
  logic [CTX-1:0]                ctx_fcsr_wr_valid = '0;

  logic [N-1:0]                  mc_inst_valid, mc_clamp_viol, mc_is_tn, mc_prev_vl_nz, mc_settle_fire;
  logic [N-1:0][3:0]             mc_op_class, mc_tile_idx, e2_op_class;
  logic [N-1:0][1:0]             mc_seed_kind;
  logic [N-1:0][2:0]             mc_frm;
  RVVConfigState                 mc_state [N-1:0];
  logic [N-1:0][CTX_BITS-1:0]    mc_ctx;
  logic [N-1:0]                  e2_valid, e2_is_tile;
  logic [N-1:0][CTX_BITS-1:0]    e2_ctx;
  logic [CTX-1:0]                e2_parked_err;
  logic [N-1:0]                  policy_reject;

  RvvCore #(
    .N(N), .CONTEXT_COUNT(CTX), .CTX_BITS(CTX_BITS)
  ) u_rvv (
    .clk(clk), .rstn(rst_n),
    .ctx_select(ctx_select), .ctx_reset(ctx_reset),
    .vstart_update_valid('0), .vstart_update_data('0),
    .vxrm(2'b00), .vxsat(1'b0), .frm(frm),
    .flush(1'b0), .ctx_flush(ctx_flush), .ctx_cancel(ctx_cancel), .ctx_gen(ctx_gen_16),
    .inst_valid(inst_valid), .inst_data(inst_data), .inst_ready(inst_ready),
    .reg_read_valid(reg_read_valid), .reg_read_data(reg_read_data),
    .freg_read_data(freg_read_data),
    .async_rd_ready(1'b1), .async_frd_ready(1'b1),
    .uop_lsu_ready_lsu2rvv('1),
    .uop_lsu_valid_lsu2rvv('0), .uop_lsu_addr_lsu2rvv('0),
    .uop_lsu_wdata_lsu2rvv('0), .uop_lsu_last_lsu2rvv('0),
    .uop_lsu_ff_tail_index_lsu2rvv('0),
    .vcsr_ready(1'b1),
`ifdef ZVT_ON
    .uop_vme2lsu_ready(1'b1), .uop_lsu2vme_valid(1'b0), .uop_lsu2vme_data('0),
    .vmeRtRdy_i(1'b1),
`endif
    .mode_check_state_o(mc_state),
    .mode_check_ctx_o(mc_ctx),
    .mode_policy_reject_i(policy_reject),
    .trap_valid_o(trap_valid_o), .trap_data_o(trap_data_o), .trap_reason_o(trap_reason_o),
    .cn_ctx_fflags_o(cn_ctx_fflags_o), .cn_ctx_vxsat_o(cn_ctx_vxsat_o),
    .ctx_fcsr_wr_valid(ctx_fcsr_wr_valid), .ctx_fcsr_wr_fflags('0), .ctx_fcsr_wr_vxsat('0),
    .e2_accept_valid_o(e2_valid), .e2_accept_ctx_o(e2_ctx),
    .e2_accept_is_tile_o(e2_is_tile), .e2_parked_accept_err_o(e2_parked_err),
    .mode_check_inst_valid_o(mc_inst_valid),
    .mode_check_op_class_o(mc_op_class),
    .mode_check_tile_idx_o(mc_tile_idx),
    .mode_check_seed_kind_o(mc_seed_kind),
    .mode_check_frm_o(mc_frm),
    .mode_check_clamp_viol_o(mc_clamp_viol),
    .mode_check_mset_is_tn_o(mc_is_tn),
    .mode_check_prev_vl_nz_o(mc_prev_vl_nz),
    .mode_check_settle_fire_o(mc_settle_fire),
    .e2_accept_op_class_o(e2_op_class)
  );

  logic [CTX-1:0]       df_inside_asm = '0;
  logic [CTX-1:0][2:0]  df_lease_phase = '{PHASE_ACTIVE, PHASE_ACTIVE};
  logic [CTX-1:0]       df_fault_pulse, df_failed;
  logic [CTX-1:0][5:0]  df_fault_code;
  logic [CTX-1:0][3:0]  df_fault_group;
  logic [CTX-1:0][3:0]  df_mode_state;
  logic [CTX-1:0][15:0] df_seeded;
  logic [31:0]          pmu_mchk, pmu_mtrans, pmu_mrest, pmu_mrej;
  logic [7:0][31:0]     pmu_fgrp;

  vme_program_policy_adapter #(
    .SLOTS(SLOTS), .SLOT_BYTES(SLOT_BYTES), .SRAM_BYTES(SRAM_BYTES),
    .SETUP_SLOTS(8), .CONTEXT_COUNT(CTX), .N(N), .FETCH_OUTSTANDING(2)
  ) u_adapter (
    .clk_i(clk), .rst_ni(rst_n),
    .g2t_valid_i(pb_g2t_valid), .g2t_ready_o(pb_g2t_ready),
    .g2t_words_i(pb_g2t_words), .g2t_frame_i(pb_g2t_frame),
    .t2g_valid_o(pb_t2g_valid), .t2g_ready_i(pb_t2g_ready),
    .t2g_words_o(pb_t2g_words), .t2g_frame_o(pb_t2g_frame),
    .program_handle_valid_o(pb_hnd_valid), .program_handle_o(pb_hnd),
    .bridge_invariant_error_o(pb_inv_err),
    .setup_valid_i(setup_valid), .setup_ready_o(setup_ready),
    .setup_program_id_i(setup_pid), .setup_version_i(setup_ver),
    .setup_package_hash_i(setup_pkg), .setup_program_epoch_i(setup_epoch),
    .setup_slot_i(setup_slot), .setup_text_base_i(setup_base),
    .setup_text_len_i(setup_len), .setup_text_digest_i(setup_digest),
    .policy_load_valid_i(pol_load_valid), .policy_load_ready_o(pol_load_ready),
    .load_program_id_i(pol_load_pid), .load_version_i(pol_load_ver),
    .load_package_hash_i(pol_load_hash), .load_program_epoch_i(pol_load_epoch),
    .load_slot_addr_i(pol_load_slot), .policy_load_word_i(pol_load_word),
    .exec_ref_inc_i(1'b0), .exec_ref_dec_i(1'b0),
    .exec_ref_prog_id_i(8'd0), .exec_ref_epoch_i(32'd0),
    .fetch_addr_i(32'd0), .fetch_allow_o(),
    .fet_valid_i(fet_valid), .fet_ready_o(fet_ready),
    .fet_key_i(fet_key), .fet_addr_i(fet_addr), .fet_len_i(fet_len),
    .fet_rsp_valid_o(), .fet_rsp_ready_i(1'b1),
    .fet_rsp_key_o(), .fet_rsp_data_o(), .fet_rsp_fault_o(), .fet_rsp_code_o(),
    .prog_port_invariant_error_o(),
    .ctx_slot_valid_i(ctx_slot_valid), .ctx_slot_i(ctx_slot),
    .ctx_reset_i(ctx_reset), .ctx_gen_i(ctx_gen_64),
    .ctx_redirect_i('0), .ctx_cancel_i(ctx_cancel),
    .ctx_task_exit_i('0), .ctx_inside_asm_block_i(df_inside_asm),
    .mode_check_inside_asm_block_i('0), .mode_check_inside_valid_i('0), .mode_check_range_missing_i('0),
    .lease_phase_i(df_lease_phase), .e1_grant_i('0),
    .lease_fault_valid_i('0), .lease_fault_code_i('0),
    .decl_wr_valid_i('0), .decl_wr_kind_i('0), .decl_wr_chain_id_i('0),
    .end_accept_i('0),
    .e2_accept_valid_i(e2_valid), .e2_accept_ctx_i(e2_ctx),
    .e2_accept_op_class_i(e2_op_class), .e2_accept_is_tile_i(e2_is_tile),
    .e2_parked_accept_err_i(e2_parked_err),
    .mode_check_inst_valid_i(mc_inst_valid),
    .mode_check_op_class_i(mc_op_class),
    .mode_check_state_i(mc_state),
    .mode_check_ctx_i(mc_ctx),
    .mode_check_tile_idx_i(mc_tile_idx),
    .mode_check_seed_kind_i(mc_seed_kind),
    .mode_check_frm_i(mc_frm),
    .mode_check_clamp_viol_i(mc_clamp_viol),
    .mode_check_mset_is_tn_i(mc_is_tn),
    .mode_check_prev_vl_nz_i(mc_prev_vl_nz),
    .mode_check_settle_fire_i(mc_settle_fire),
    .mode_policy_reject_o(policy_reject),
    .is_resident_o(is_resident), .is_ready_o(is_ready), .is_slot_valid_o(is_slot_valid),
    .is_fault_o(is_fault), .is_fault_seen_o(is_fault_seen), .is_fault_code_o(is_fault_code),
    .slot_policy_active_o(slot_pol_active), .slot_is_vme_o(slot_is_vme),
    .slot_drain_wl_o(), .slot_wait_ev_mask_o(),
    .policy_load_fault_o(pol_load_fault), .policy_missing_fault_o(pol_missing_fault),
    .ctx_fault_pulse_o(df_fault_pulse), .ctx_failed_o(df_failed),
    .ctx_fault_code_o(df_fault_code), .ctx_fault_group_o(df_fault_group),
    .ctx_mode_state_o(df_mode_state),
    .ctx_tile_seeded_o(df_seeded), .ctx_chain_state_o(), .ctx_drain_active_o(),
    .ctx_pending_valid_o(), .ctx_pending_kind_o(), .ctx_pending_chain_id_o(),
    .ctx_end_accepted_o(), .ctx_open_chain_any_o(), .ctx_final_drain_wl_o(),
    .pmu_policy_install_cnt_o(pmu_pol_inst_cnt),
    .pmu_policy_invalidate_cnt_o(pmu_pol_inv_cnt),
    .pmu_mode_check_cnt_o(pmu_mchk), .pmu_mode_trans_cnt_o(pmu_mtrans),
    .pmu_mode_restore_cnt_o(pmu_mrest), .pmu_mode_reject_cnt_o(pmu_mrej),
    .pmu_chain_first_cnt_o(), .pmu_chain_continue_cnt_o(),
    .pmu_chain_final_cnt_o(), .pmu_chain_single_ff_cnt_o(),
    .pmu_drain_op_cnt_o(), .pmu_fault_group_cnt_o(pmu_fgrp),
    .pmu_redirect_sticky_cnt_o()
  );
  // =========================================================================
  // 4. Monitors & Helpers
  // =========================================================================
  int          trap_cnt = 0;
  logic [2:0]  last_trap_reason = 3'd0;
  int          is_fault_cnt = 0;
  logic [63:0] last_is_fault_code = '0;
  logic [63:0] last_ack_handle = '0;
  bit          last_t2g_seen = 1'b0;
  logic [63:0] last_t2g_type = '0;
  logic [1087:0] last_t2g_frame = '0;

  always @(posedge clk) begin
    if (rst_n) begin
      if (trap_valid_o) begin
        trap_cnt         <= trap_cnt + 1;
        last_trap_reason <= trap_reason_o;
      end
      if (is_fault) begin
        is_fault_cnt       <= is_fault_cnt + 1;
        last_is_fault_code <= is_fault_code;
      end
      if (pb_t2g_valid && pb_t2g_ready) begin
        last_t2g_seen  <= 1'b1;
        last_t2g_type  <= pb_t2g_frame[63:0];
        last_t2g_frame <= pb_t2g_frame;
        if (pb_hnd_valid) last_ack_handle <= pb_hnd;
      end
    end
  end

  // RVV/VME instruction encoders
  function automatic logic [24:0] enc_vsetivli(input logic [9:0] zimm10, input logic [4:0] uimm5);
    return {2'b11, zimm10, uimm5, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_msetmtype();
    return {7'b1000010, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_msettn();
    return {7'b1000100, 3'b000, 2'b00, 5'd1, 3'b111, 5'd3};
  endfunction
  function automatic logic [24:0] enc_vtzero(input logic [3:0] tile);
    return {6'b010000, 1'b1, 5'b11110, 5'd0, 3'b110, {tile, 1'b0}};
  endfunction
  function automatic logic [24:0] enc_vfncvtbf16(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b010010, 1'b1, vs2, 5'b11101, 3'b001, vd};
  endfunction
  function automatic logic [24:0] enc_vmv_v_x(input logic [4:0] vd);
    return {6'b010111, 1'b1, 5'd0, 5'd1, 3'b100, vd};
  endfunction
  function automatic logic [24:0] enc_vfdiv_vf(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b100000, 1'b1, vs2, 5'd1, 3'b101, vd};
  endfunction

  task automatic step_clk(input int ncyc = 1);
    for (int k = 0; k < ncyc; k++) @(posedge clk);
  endtask

  task automatic reset_ctx(input int c);
    @(negedge clk);
    ctx_reset[c] = 1'b1;
    @(posedge clk);
    @(negedge clk);
    ctx_reset[c] = 1'b0;
    @(posedge clk);
  endtask

  logic [31:0] seq_ctr = 32'd1;
  task automatic issue_one(
    input int c,
    input RVVOpCode opc,
    input logic [24:0] bits,
    input logic [31:0] rs1,
    input logic [31:0] rs2,
    input logic [31:0] fs1 = 32'd0,
    input logic [2:0]  use_frm = 3'd0
  );
    @(negedge clk);
    ctx_select         = CTX_BITS'(c);
    frm                = use_frm;
    inst_valid         = '0;
    inst_valid[0]      = 1'b1;
    inst_data[0].pc    = {seq_ctr[29:0], 2'b00};
    inst_data[0].opcode = opc;
    inst_data[0].bits  = bits;
    inst_data[0].rob_tag = {32'd0, seq_ctr[30:0], c[0]};
    next_rs1[0]        = rs1;
    next_rs2[0]        = rs2;
    next_fs1[0]        = fs1;
    seq_ctr            = seq_ctr + 32'd1;
    do @(posedge clk); while (!inst_ready[0]);
    @(negedge clk);
    inst_valid = '0;
    // Wait 2 cycles for RvvFrontEnd settlement + state commit
    step_clk(2);
  endtask

  // ---- PROGRAM channel frame drivers (through real program_bridge -> install_service) ----
  task automatic send_pb_slot(input int nwords, input logic [1087:0] frame);
    @(negedge clk);
    pb_g2t_valid = 1'b1;
    pb_g2t_words = 5'(nwords);
    pb_g2t_frame = frame;
    do @(posedge clk); while (!pb_g2t_ready);
    @(negedge clk);
    pb_g2t_valid = 1'b0;
  endtask

  task automatic send_prog_header(
    input logic [63:0] mtype,
    input int pwords,
    input logic [63:0] pw0, pw1, pw2, pw3, pw4, pw5, pw6, pw7
  );
    logic [1087:0] f;
    f = '0;
    f[0*64 +: 64]  = mtype;
    f[1*64 +: 64]  = 64'(pwords);
    f[2*64 +: 64]  = 64'd0;
    f[3*64 +: 64]  = 64'd0;
    f[4*64 +: 64]  = pw0;
    f[5*64 +: 64]  = pw1;
    f[6*64 +: 64]  = pw2;
    f[7*64 +: 64]  = pw3;
    f[8*64 +: 64]  = pw4;
    f[9*64 +: 64]  = pw5;
    f[10*64 +: 64] = pw6;
    if (pwords > 7) f[11*64 +: 64] = pw7;
    send_pb_slot(4 + pwords, f);
  endtask

  task automatic wait_t2g_msg(input logic [63:0] want_type, output logic [63:0] hnd_out);
    int g;
    hnd_out = '0;
    g = 0;
    while (1) begin
      @(posedge clk);
      if (last_t2g_seen && last_t2g_type == want_type) begin
        hnd_out = last_ack_handle;
        last_t2g_seen = 1'b0;
        return;
      end
      g++;
      if (g > 20000) $fatal(1, "C045_ASSERT timeout waiting for T2G msg %0d", want_type);
    end
  endtask

  // Stream Loader-compiled policy words into vme_policy_store staging table
  task automatic load_policy_stream(
    input int prog_idx,
    input logic [63:0] pid, ver, epoch, slot_addr,
    input logic [255:0] pkg_hash
  );
    int nw;
    nw = PROG_POL_LEN[prog_idx];
    for (int k = 0; k < nw; k++) begin
      @(negedge clk);
      pol_load_valid = 1'b1;
      pol_load_pid   = pid;
      pol_load_ver   = ver;
      pol_load_hash  = pkg_hash;
      pol_load_epoch = epoch;
      pol_load_slot  = slot_addr;
      pol_load_word  = PROG_POL_WORDS[prog_idx][k];
      do @(posedge clk); while (!pol_load_ready);
    end
    @(negedge clk);
    pol_load_valid = 1'b0;
  endtask

  // Full C039 cold install: setup + policy stream + INSTALL + READ_REQ/RESP + ACK + READY
  task automatic install_program(
    input int prog_idx,
    input bit corrupt_byte,
    input bit send_ready,
    output bit installed_ok
  );
    logic [63:0]  pid, ver, epoch, saddr, tlen, hnd;
    logic [255:0] pkgh, tdig;
    int           off, clen, nblob;
    int           flt_before;
    logic [1087:0] bf;

    pid   = PROG_PID[prog_idx];
    ver   = PROG_VER[prog_idx];
    epoch = PROG_EPOCH[prog_idx];
    saddr = PROG_SLOT_ADDR[prog_idx];
    tlen  = PROG_TEXT_LEN[prog_idx];
    pkgh  = PROG_PKG_HASH[prog_idx];
    tdig  = PROG_TEXT_DIGEST[prog_idx];
    flt_before = is_fault_cnt;
    installed_ok = 1'b0;

    // 1. Trusted policy stream from Loader -> vme_policy_store staging
    load_policy_stream(prog_idx, pid, ver, epoch, saddr, pkgh);

    // 2. Trusted setup beat -> C039 install_service
    @(negedge clk);
    setup_valid  = 1'b1;
    setup_pid    = pid;
    setup_ver    = ver;
    setup_pkg    = pkgh;
    setup_epoch  = epoch;
    setup_slot   = saddr;
    setup_base   = saddr;
    setup_len    = tlen;
    setup_digest = tdig;
    do @(posedge clk); while (!setup_ready);
    @(negedge clk);
    setup_valid = 1'b0;

    // 3. PROGRAM_INSTALL frame on G2T through program_bridge
    last_t2g_seen = 1'b0;
    send_prog_header(64'(CN_MSG_PROGRAM_INSTALL), CN_WORDS_PROGRAM_INSTALL,
                     pid, ver, pkgh[63:0], pkgh[127:64], pkgh[191:128], pkgh[255:192],
                     epoch, saddr);

    // 4. Serve PROGRAM_READ_REQ chunks (64 bytes per chunk) with real ELF bytes
    off = 0;
    while (off < int'(tlen)) begin
      wait_t2g_msg(64'(CN_MSG_PROGRAM_READ_REQ), hnd);
      clen = ((int'(tlen) - off) > 64) ? 64 : (int'(tlen) - off);
      send_prog_header(64'(CN_MSG_PROGRAM_READ_RESP), CN_WORDS_PROGRAM_READ_RESP,
                       pid, ver, pkgh[63:0], pkgh[127:64], pkgh[191:128], pkgh[255:192],
                       epoch, 64'(clen));
      nblob = (clen + 7) / 8;
      bf = '0;
      for (int b = 0; b < clen; b++) begin
        logic [7:0] by;
        by = PROG_TEXT_BYTES[prog_idx][off + b];
        if (corrupt_byte && off == 0 && b == 0) by = by ^ 8'hFF;
        bf[b*8 +: 8] = by;
      end
      send_pb_slot(nblob, bf);
      off = off + clen;
    end

    if (corrupt_byte) begin
      // Wait for SHA-256 verification to reject with FC_INVALID_DESCRIPTOR
      for (int g = 0; g < 8000; g++) begin
        @(posedge clk);
        if (is_fault_cnt > flt_before) begin
          installed_ok = 1'b0;
          return;
        end
      end
      $fatal(1, "C045_ASSERT corrupted install did not fault");
    end

    // 5. Wait for PROGRAM_INSTALL_ACK from real install_service
    wait_t2g_msg(64'(CN_MSG_PROGRAM_INSTALL_ACK), hnd);

    // 6. Optionally echo PROGRAM_READY with ACK handle
    if (send_ready) begin
      send_prog_header(64'(CN_MSG_PROGRAM_READY), CN_WORDS_PROGRAM_READY,
                       pid, ver, pkgh[63:0], pkgh[127:64], pkgh[191:128], pkgh[255:192],
                       epoch, hnd);
      step_clk(24);
      installed_ok = 1'b1;
    end
  endtask

  task automatic invalidate_program(input int prog_idx);
    logic [63:0]  pid, ver, epoch, hnd;
    logic [255:0] pkgh;
    pid   = PROG_PID[prog_idx];
    ver   = PROG_VER[prog_idx];
    epoch = PROG_EPOCH[prog_idx];
    pkgh  = PROG_PKG_HASH[prog_idx];
    last_t2g_seen = 1'b0;
    send_prog_header(64'(CN_MSG_PROGRAM_INVALIDATE), CN_WORDS_PROGRAM_INVALIDATE,
                     pid, ver, pkgh[63:0], pkgh[127:64], pkgh[191:128], pkgh[255:192],
                     epoch, 64'd0);
    wait_t2g_msg(64'(CN_MSG_INVALIDATE_ACK), hnd);
    step_clk(3);
  endtask

  // =========================================================================
  // 5. Test Cases & JSON Report
  // =========================================================================
  bit p01, p02, p03, p04, p05;
  bit c1_pre_ready_closed, c1_both_active;
  bit c2_ref_ok, c2_tail_ok, c2_ref_rej_tail, c2_tail_rej_tk2;
  bit c3_restore_ok, c3_missing_restore_rej, c3_vset_in_asm_rej;
  bit c4_int8_rej, c4_bad_trans_rej, c4_clamp_rej, c4_narrow_ok, c4_narrow_bad_frm_rej;
  bit c4_frdyn_rej, c4_arith_not_proto_fault;
  bit c5_inv_closed, c5_bad_digest_rej, c5_c048_ok;
  logic [4:0] c4_observed_fflags;
  bit p06;
  bit c6_seed1_fp32_rej, c6_seed2_bf16_rej, c6_seed4_ok;

  initial begin
    // Reset
    rst_n = 1'b0;
    step_clk(5);
    rst_n = 1'b1;
    step_clk(3);

    // -----------------------------------------------------------------------
    // Case 01: Real Loader -> program_bridge -> install_service -> vme_policy_store
    // -----------------------------------------------------------------------
    begin
      bit ok0, ok1;
      logic [63:0] hnd0;
      // Install Program 0 (reference, slot 0) WITHOUT PROGRAM_READY first -> must stay closed!
      install_program(0, 1'b0, 1'b0, ok0);
      step_clk(3);
      c1_pre_ready_closed = (slot_pol_active == 2'b00);
      // Now send PROGRAM_READY for Program 0
      hnd0 = last_ack_handle;
      send_prog_header(64'(CN_MSG_PROGRAM_READY), CN_WORDS_PROGRAM_READY,
                       PROG_PID[0], PROG_VER[0],
                       PROG_PKG_HASH[0][63:0], PROG_PKG_HASH[0][127:64],
                       PROG_PKG_HASH[0][191:128], PROG_PKG_HASH[0][255:192],
                       PROG_EPOCH[0], hnd0);
      step_clk(24);
      // Install Program 1 (tail, slot 1) with PROGRAM_READY
      install_program(1, 1'b0, 1'b1, ok1);
      c1_both_active = (slot_pol_active == 2'b11) && (slot_is_vme == 2'b11) &&
                       (pmu_pol_inst_cnt == 32'd2) && !pol_load_fault && !pb_inv_err;
      p01 = c1_pre_ready_closed && c1_both_active;
    end

    // Bind Context 0 -> Slot 0 (reference), Context 1 -> Slot 1 (tail)
    ctx_slot_valid = 2'b11;
    ctx_slot[0]    = 1'b0;
    ctx_slot[1]    = 1'b1;
    step_clk(1);

    // -----------------------------------------------------------------------
    // Case 02: Per-slot table-driven mode/transition checks (dual-Context live!)
    // -----------------------------------------------------------------------
    begin
      int t0;
      reset_ctx(0);
      reset_ctx(1);
      t0 = trap_cnt;
      // Ctx0 (reference): NONE -> FP32-MAC -> msettn(16) -> msettn(8) -> BF16-TK1 -> BF16-TK2 -> FP32-MAC -> vtzero
      issue_one(0, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      issue_one(0, RVV, enc_msettn(),    32'd16,    32'd0);
      issue_one(0, RVV, enc_msettn(),    32'd8,     32'd0); // self-edge FP32->FP32
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      issue_one(0, RVV, enc_msetmtype(), 32'd16450, 32'd457);
      issue_one(0, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      c2_ref_ok = (trap_cnt == t0) && !df_failed[0] && (df_mode_state[0] == MODE_ST_BASE);

      // Ctx1 (tail, tm=9): NONE -> FP32-MAC -> BF16-MAC-TK1(mtype=9250, tm=9) -> FP32-MAC -> vtzero
      t0 = trap_cnt;
      issue_one(1, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      issue_one(1, RVV, enc_msettn(),    32'd8,     32'd0);
      issue_one(1, RVV, enc_msetmtype(), 32'd9250,  32'd457); // tm=9 tail mode!
      issue_one(1, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      issue_one(1, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      c2_tail_ok = (trap_cnt == t0) && !df_failed[1] && (df_mode_state[1] == MODE_ST_BASE);

      // Negative A: Ctx0 (reference) tries tail mode 9250 -> MUST REJECT (PFLT_MODE_NOT_IN_TABLE)
      t0 = trap_cnt;
      issue_one(0, RVV, enc_msetmtype(), 32'd9250, 32'd457);
      c2_ref_rej_tail = (trap_cnt > t0) && df_failed[0] &&
                        (df_fault_code[0] == PFLT_MODE_NOT_IN_TABLE) &&
                        (df_fault_group[0] == FGRP_F8);

      // Negative B: Ctx1 (tail) tries reference TK=2 mode 16450 -> MUST REJECT (PFLT_MODE_NOT_IN_TABLE)
      t0 = trap_cnt;
      issue_one(1, RVV, enc_msetmtype(), 32'd16450, 32'd457);
      c2_tail_rej_tk2 = (trap_cnt > t0) && df_failed[1] &&
                        (df_fault_code[1] == PFLT_MODE_NOT_IN_TABLE) &&
                        (df_fault_group[1] == FGRP_F8);

      p02 = c2_ref_ok && c2_tail_ok && c2_ref_rej_tail && c2_tail_rej_tk2;
    end

    // -----------------------------------------------------------------------
    // Case 03: CLEARED -> mode restore positive + missing-restore & vset-in-asm negatives
    // -----------------------------------------------------------------------
    begin
      int t0;
      logic [31:0] r0;
      reset_ctx(0);
      reset_ctx(1);
      r0 = pmu_mrest;
      t0 = trap_cnt;
      // Positive: Ctx0 FP32-MAC -> BF16-TK1 -> inter-block vsetivli (CLEARED) -> msetmtype(FP32-MAC) -> vtzero
      issue_one(0, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      issue_one(0, RVV, enc_vsetivli(10'h0d0, 5'd4), 32'd0, 32'd0); // inter-block vset -> CLEARED
      c3_restore_ok = (df_mode_state[0] == MODE_ST_CLEARED);
      issue_one(0, RVV, enc_msetmtype(), 32'd16417, 32'd210); // restore preamble
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      c3_restore_ok = c3_restore_ok && (trap_cnt == t0) && !df_failed[0] &&
                      (pmu_mrest == r0 + 32'd1) && (df_mode_state[0] == MODE_ST_BASE);

      // Negative A: Ctx1 enters CLEARED and touches mt WITHOUT restore -> PFLT_MISSING_RESTORE_PREAMBLE
      issue_one(1, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      issue_one(1, RVV, enc_vsetivli(10'h0d0, 5'd4), 32'd0, 32'd0);
      t0 = trap_cnt;
      issue_one(1, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      c3_missing_restore_rej = (trap_cnt > t0) && df_failed[1] &&
                               (df_fault_code[1] == PFLT_MISSING_RESTORE_PREAMBLE) &&
                               (df_fault_group[1] == FGRP_F8);

      // Negative B: Ctx0 issues vsetivli INSIDE controlled asm block -> PFLT_VSET_INSIDE_ASM_BLOCK
      reset_ctx(0);
      issue_one(0, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      df_inside_asm[0] = 1'b1;
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vsetivli(10'h0d0, 5'd4), 32'd0, 32'd0);
      df_inside_asm[0] = 1'b0;
      c3_vset_in_asm_rej = (trap_cnt > t0) && df_failed[0] &&
                           (df_fault_code[0] == PFLT_VSET_INSIDE_ASM_BLOCK) &&
                           (df_fault_group[0] == FGRP_F8);

      p03 = c3_restore_ok && c3_missing_restore_rej && c3_vset_in_asm_rej;
    end

    // -----------------------------------------------------------------------
    // Case 04: INT8 disabled, illegal transition, field bounds, narrow frm,
    //          AND proof that arithmetic FP overflow/DZ is NOT an F1..F8 protocol fault
    // -----------------------------------------------------------------------
    begin
      int t0;
      logic [31:0] f8_before;
      // (a) INT8 disabled hit (16419, 192) -> PFLT_DISABLED_MODE
      reset_ctx(0);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_msetmtype(), 32'd16419, 32'd192);
      c4_int8_rej = (trap_cnt > t0) && df_failed[0] &&
                    (df_fault_code[0] == PFLT_DISABLED_MODE) &&
                    (df_fault_group[0] == FGRP_F8);

      // (b) Illegal transition NONE -> BF16-MAC-TK1 (skipping seed FP32-MAC) -> PFLT_TRANSITION_NOT_IN_TABLE
      reset_ctx(0);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      c4_bad_trans_rej = (trap_cnt > t0) && df_failed[0] &&
                         (df_fault_code[0] == PFLT_TRANSITION_NOT_IN_TABLE) &&
                         (df_fault_group[0] == FGRP_F8);

      // (c) Field-bound clamp violation: tm=20 (>16) on msetmtype -> PFLT_FIELD_BOUND_VIOL
      reset_ctx(0);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_msetmtype(), (32'd20 << 10) | (32'd1 << 5) | 32'd1, 32'd210);
      c4_clamp_rej = (trap_cnt > t0) && df_failed[0] &&
                     (df_fault_code[0] == PFLT_FIELD_BOUND_VIOL) &&
                     (df_fault_group[0] == FGRP_F8);

      // (d) Narrowing vfncvtbf16.f.f.w: frm=0 PASS, frm=1 REJECT, frm=7 (FRDYN) REJECT
      reset_ctx(0);
      issue_one(0, RVV, enc_vsetivli(10'h0c8, 5'd4), 32'd0, 32'd0); // SEW16 LMUL1
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vfncvtbf16(5'd4, 5'd2), 32'd0, 32'd0, 32'd0, 3'd0);
      c4_narrow_ok = (trap_cnt == t0) && !df_failed[0];

      t0 = trap_cnt;
      issue_one(0, RVV, enc_vfncvtbf16(5'd4, 5'd2), 32'd0, 32'd0, 32'd0, 3'd1); // RTZ != 0
      c4_narrow_bad_frm_rej = (trap_cnt > t0) && df_failed[0] &&
                              (df_fault_code[0] == PFLT_NARROW_ILLEGAL_FRM) &&
                              (df_fault_group[0] == FGRP_F8);

      reset_ctx(0);
      issue_one(0, RVV, enc_vsetivli(10'h0c8, 5'd4), 32'd0, 32'd0);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vfncvtbf16(5'd4, 5'd2), 32'd0, 32'd0, 32'd0, 3'd7); // FRDYN=7
      c4_frdyn_rej = (trap_cnt > t0) && df_failed[0] &&
                     (df_fault_code[0] == PFLT_FRM_ILLEGAL) &&
                     (df_fault_group[0] == FGRP_F8);

      // (e) Arithmetic exception (1.0 / 0.0 -> DZ=0x08 in real RvvCore FPU) MUST NOT trip F1..F8!
      reset_ctx(0);
      @(negedge clk); ctx_fcsr_wr_valid[0] = 1'b1; @(posedge clk);
      @(negedge clk); ctx_fcsr_wr_valid[0] = 1'b0; @(posedge clk);
      f8_before = pmu_fgrp[7];
      issue_one(0, RVV, enc_vsetivli(10'h0d0, 5'd4), 32'd0, 32'd0); // SEW32 LMUL1 vl=4
      issue_one(0, RVV, enc_vmv_v_x(5'd2), 32'h3f800000, 32'd0);    // v2 = 1.0f
      issue_one(0, RVV, enc_vfdiv_vf(5'd4, 5'd2), 32'd0, 32'd0, 32'h00000000, 3'd0); // 1.0 / 0.0 -> DZ
      step_clk(40);
      c4_observed_fflags = cn_ctx_fflags_o[0];
      c4_arith_not_proto_fault = ((c4_observed_fflags & 5'h08) != 5'd0) &&
                                 !df_failed[0] && (pmu_fgrp[7] == f8_before);

      p04 = c4_int8_rej && c4_bad_trans_rej && c4_clamp_rej && c4_narrow_ok &&
            c4_narrow_bad_frm_rej && c4_frdyn_rej && c4_arith_not_proto_fault;
    end

    // -----------------------------------------------------------------------
    // Case 05: Real PROGRAM_INVALIDATE -> fail-closed, bad-digest rejection,
    //          then install custom C048 tm=12 template on Slot 1
    // -----------------------------------------------------------------------
    begin
      bit ok_bad, ok_c048;
      int t0;
      // Invalidate Slot 1 (tail) via real C039 PROGRAM_INVALIDATE -> INVALIDATE_ACK
      invalidate_program(1);
      reset_ctx(1);
      t0 = trap_cnt;
      issue_one(1, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      c5_inv_closed = (slot_pol_active == 2'b01) && (pmu_pol_inv_cnt == 32'd1) &&
                      (trap_cnt > t0) && df_failed[1] &&
                      (df_fault_code[1] == PFLT_SLOT_NOT_RESIDENT);

      // Bad-digest install of Program 2 targeting Slot 1 -> rejected by install_service SHA-256!
      install_program(2, 1'b1, 1'b1, ok_bad);
      step_clk(4);
      c5_bad_digest_rej = (!ok_bad) && (slot_pol_active == 2'b01) &&
                          (last_is_fault_code == 64'(FC_INVALID_DESCRIPTOR));

      // Clean install of custom C048 tm=12 template (Program 3) into Slot 1
      install_program(3, 1'b0, 1'b1, ok_c048);
      reset_ctx(1);
      t0 = trap_cnt;
      // Execute C048-specific modes tm=12: 12321 (FP32-TAIL) -> 12322 (BF16-TAIL) -> vtzero!
      issue_one(1, RVV, enc_msetmtype(), 32'd12321, 32'd210);
      issue_one(1, RVV, enc_msetmtype(), 32'd12322, 32'd457);
      issue_one(1, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      c5_c048_ok = ok_c048 && (slot_pol_active == 2'b11) && (trap_cnt == t0) &&
                   !df_failed[1] && (df_mode_state[1] == 4'(MODE_ST_BASE + 1));

      p05 = c5_inv_closed && c5_bad_digest_rej && c5_c048_ok;
    end

    // -----------------------------------------------------------------------
    // Case 06: vtzero destination-tile alignment (de2 check_mtd_align mirror).
    // A misaligned seed never issues a ZVT uop, so it must be rejected here
    // with its own tag (PFLT_FIELD_BOUND_VIOL, F8) and must NOT mark the tile
    // seeded; an aligned but different tile seeds normally.
    // -----------------------------------------------------------------------
    begin
      int t0;
      // (a) FP32-TAIL 12321 (SEW32/mtwiden1 -> EEW32): vtzero tile 1 REJECT
      reset_ctx(1);
      issue_one(1, RVV, enc_msetmtype(), 32'd12321, 32'd210);
      t0 = trap_cnt;
      issue_one(1, RVV, enc_vtzero(4'd1), 32'd0, 32'd0);
      c6_seed1_fp32_rej = (trap_cnt > t0) && df_failed[1] &&
                          (df_fault_code[1] == PFLT_FIELD_BOUND_VIOL) &&
                          (df_fault_group[1] == FGRP_F8) &&
                          (df_seeded[1] == 16'd0);

      // (b) BF16-TAIL 12322 (SEW16/mtwiden2 -> EEW32): vtzero tile 2 REJECT
      reset_ctx(1);
      issue_one(1, RVV, enc_msetmtype(), 32'd12321, 32'd210);
      issue_one(1, RVV, enc_msetmtype(), 32'd12322, 32'd457);
      t0 = trap_cnt;
      issue_one(1, RVV, enc_vtzero(4'd2), 32'd0, 32'd0);
      c6_seed2_bf16_rej = (trap_cnt > t0) && df_failed[1] &&
                          (df_fault_code[1] == PFLT_FIELD_BOUND_VIOL) &&
                          (df_fault_group[1] == FGRP_F8) &&
                          (df_seeded[1] == 16'd0);

      // (c) Positive: tile 4 is EEW32-aligned and seeds normally (tile 4 only)
      reset_ctx(1);
      issue_one(1, RVV, enc_msetmtype(), 32'd12321, 32'd210);
      t0 = trap_cnt;
      issue_one(1, RVV, enc_vtzero(4'd4), 32'd0, 32'd0);
      c6_seed4_ok = (trap_cnt == t0) && !df_failed[1] &&
                    (df_seeded[1] == 16'h0010);

      p06 = c6_seed1_fp32_rej && c6_seed2_bf16_rej && c6_seed4_ok;
    end

    // Emit structured JSON report
    begin
      bit all_ok;
      all_ok = p01 && p02 && p03 && p04 && p05 && p06;
      $display("===C045_POLICY_JSON_BEGIN===");
      $display("{");
      $display("  \"overall_pass\": %s,", all_ok ? "true" : "false");
      $display("  \"cases\": {");
      $display("    \"01_install_chain_ref_and_tail\": {\"pass\": %s, \"pre_ready_closed\": %s, \"both_active\": %s},",
               p01 ? "true" : "false", c1_pre_ready_closed ? "true" : "false", c1_both_active ? "true" : "false");
      $display("    \"02_per_slot_table_driven_dual_ctx\": {\"pass\": %s, \"ref_ok\": %s, \"tail_ok\": %s, \"ref_rej_tail\": %s, \"tail_rej_tk2\": %s},",
               p02 ? "true" : "false", c2_ref_ok ? "true" : "false", c2_tail_ok ? "true" : "false",
               c2_ref_rej_tail ? "true" : "false", c2_tail_rej_tk2 ? "true" : "false");
      $display("    \"03_cleared_interblock_vset_and_restore\": {\"pass\": %s, \"restore_ok\": %s, \"missing_restore_rej\": %s, \"vset_in_asm_rej\": %s},",
               p03 ? "true" : "false", c3_restore_ok ? "true" : "false",
               c3_missing_restore_rej ? "true" : "false", c3_vset_in_asm_rej ? "true" : "false");
      $display("    \"04_int8_disabled_bounds_transition_frm\": {\"pass\": %s, \"int8_rej\": %s, \"bad_trans_rej\": %s, \"clamp_rej\": %s, \"narrow_ok\": %s, \"narrow_bad_frm_rej\": %s, \"frdyn_rej\": %s, \"arith_not_proto_fault\": %s, \"observed_fflags\": %0d},",
               p04 ? "true" : "false", c4_int8_rej ? "true" : "false", c4_bad_trans_rej ? "true" : "false",
               c4_clamp_rej ? "true" : "false", c4_narrow_ok ? "true" : "false",
               c4_narrow_bad_frm_rej ? "true" : "false", c4_frdyn_rej ? "true" : "false",
               c4_arith_not_proto_fault ? "true" : "false", int'(c4_observed_fflags));
      $display("    \"05_invalidate_bad_digest_and_c048_custom_template\": {\"pass\": %s, \"inv_closed\": %s, \"bad_digest_rej\": %s, \"c048_ok\": %s},",
               p05 ? "true" : "false", c5_inv_closed ? "true" : "false",
               c5_bad_digest_rej ? "true" : "false", c5_c048_ok ? "true" : "false");
      $display("    \"06_vtzero_mtd_alignment\": {\"pass\": %s, \"seed1_fp32_rej\": %s, \"seed2_bf16_rej\": %s, \"seed4_ok\": %s}",
               p06 ? "true" : "false", c6_seed1_fp32_rej ? "true" : "false",
               c6_seed2_bf16_rej ? "true" : "false", c6_seed4_ok ? "true" : "false");
      $display("  },");
      $display("  \"pmu\": {");
      $display("    \"policy_install_cnt\": %0d,", int'(pmu_pol_inst_cnt));
      $display("    \"policy_invalidate_cnt\": %0d,", int'(pmu_pol_inv_cnt));
      $display("    \"mode_check_cnt\": %0d,", int'(pmu_mchk));
      $display("    \"mode_trans_cnt\": %0d,", int'(pmu_mtrans));
      $display("    \"mode_restore_cnt\": %0d,", int'(pmu_mrest));
      $display("    \"mode_reject_cnt\": %0d,", int'(pmu_mrej));
      $display("    \"fault_f8_cnt\": %0d", int'(pmu_fgrp[7]));
      $display("  }");
      $display("}");
      $display("===C045_POLICY_JSON_END===");
      if (!all_ok) $fatal(1, "C045_ASSERT tb_vme_policy FAILED");
      $finish;
    end
  end
endmodule
