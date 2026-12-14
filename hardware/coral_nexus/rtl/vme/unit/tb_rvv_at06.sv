// AT-06 dedicated RvvCore + real C031 lsu_mslot + C029 l1_bank unit testbench.
// Verifies CU-07 / AT-06 white-box RTL invariants on authorized NUM_FALU=2 RVV:
//   A. dual_path_throughput: sustained dual-FALU parallel execution (>4.0 eff FP32
//      elems/active-edge, both units active, exact conservation & C047 VRF readback).
//   B. mask_tail_cfg_flags_lsu: real v0.t + vl<VLMAX tail masks with FP32 sNaN
//      sentinels, distinct per-Context frm (RTZ vs RUP) & fflags (OF|NX vs UF|NX),
//      exact vd_type==BODY_ACTIVE effective elements, and concurrent C031 LSU.
//   C. cancel_isolation: mid-flight ctx_cancel[0] excludes cancelled uops from
//      effective elements/VRF/fflags while peer ctx1 completes bit-exactly.
//   D. vme_drain_nonblock: 48-cycle held unrelated VME drain (uop_vme2lsu_ready=0)
//      does NOT block ctx1 normal RVV FALU execution or C031 LSU completion.
// Paired with 6 RTL mutants (at06-01..06-*.patch) targeting named AT06_ASSERT tags.

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_rvv_at06;
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;

  localparam int CTX = 2;
  localparam int N = 4;
  localparam int CTX_BITS = 1;

  logic clk = 1'b0;
  logic rstn = 1'b0;
  always #5 clk = ~clk;

  // --- RvvCore signals ---
  logic [CTX_BITS-1:0]                     ctx_select;
  logic [CTX-1:0]                          ctx_reset;
  logic [CTX-1:0]                          vstart_update_valid;
  logic [CTX-1:0][`VSTART_WIDTH-1:0]       vstart_update_data;
  logic [1:0]                              vxrm;
  logic                                    vxsat;
  logic [2:0]                              frm;
  logic                                    flush;
  logic [CTX-1:0]                          ctx_flush;
  logic [CTX-1:0]                          ctx_cancel;
  logic [CTX-1:0][15:0]                    ctx_gen;

  logic [N-1:0]                            inst_valid;
  RVVInstruction [N-1:0]                   inst_data;
  logic [N-1:0]                            inst_ready;
  logic [(2*N)-1:0]                        reg_read_valid;
  logic [(2*N)-1:0][31:0]                  reg_read_data;
  logic [N-1:0][31:0]                      freg_read_data;
  logic [N-1:0][31:0]                      next_rs1, next_rs2, next_fs1;

  logic                                    async_rd_valid;
  logic [4:0]                              async_rd_addr;
  logic [31:0]                             async_rd_data;
  logic [`ROB_TAG_WIDTH-1:0]               async_rd_tag;
  logic                                    async_rd_ready;

  logic [`NUM_LSU-1:0]                     uop_lsu_valid_rvv2lsu;
  logic [`NUM_LSU-1:0]                     uop_lsu_vregfile_valid_rvv2lsu;
  logic [`NUM_LSU-1:0][4:0]                uop_lsu_vregfile_addr_rvv2lsu;
  logic [`NUM_LSU-1:0][127:0]              uop_lsu_vregfile_data_rvv2lsu;
  logic [`NUM_LSU-1:0]                     uop_lsu_v0_valid_rvv2lsu;
  logic [`NUM_LSU-1:0][15:0]               uop_lsu_v0_data_rvv2lsu;
  logic [`NUM_LSU-1:0]                     uop_lsu_ready_lsu2rvv;
  logic [CTX-1:0]                          uop_lsu_ctx_ready_lsu2rvv;
  logic [`NUM_LSU-1:0][`CN_OWNER_ID_WIDTH-1:0]   uop_lsu_owner_id_rvv2lsu;
  logic [`NUM_LSU-1:0][`ROB_TAG_WIDTH-1:0]       uop_lsu_rob_tag_rvv2lsu;
  logic [`NUM_LSU-1:0][`ROB_DEPTH_WIDTH-1:0]     uop_lsu_rob_entry_rvv2lsu;
  logic [`NUM_LSU-1:0][`CN_FLUSH_GEN_WIDTH-1:0]  uop_lsu_flush_gen_rvv2lsu;
  logic [`NUM_LSU-1:0][15:0]                     uop_lsu_ctx_gen_rvv2lsu;
  logic [`NUM_LSU-1:0]                           uop_lsu_is_store_rvv2lsu;

  logic [`NUM_LSU-1:0]                     uop_lsu_valid_lsu2rvv;
  logic [`NUM_LSU-1:0][4:0]                uop_lsu_addr_lsu2rvv;
  logic [`NUM_LSU-1:0][127:0]              uop_lsu_wdata_lsu2rvv;
  logic [`NUM_LSU-1:0]                     uop_lsu_last_lsu2rvv;
  logic [`NUM_LSU-1:0][$clog2(`VLENB):0]   uop_lsu_ff_tail_index_lsu2rvv;
  logic [`NUM_LSU-1:0][`CN_OWNER_ID_WIDTH-1:0]   uop_lsu_owner_id_lsu2rvv;
  logic [`NUM_LSU-1:0][`ROB_DEPTH_WIDTH-1:0]     uop_lsu_rob_entry_lsu2rvv;
  logic [`NUM_LSU-1:0][`CN_FLUSH_GEN_WIDTH-1:0]  uop_lsu_flush_gen_lsu2rvv;
  logic [`NUM_LSU-1:0][15:0]                     uop_lsu_ctx_gen_lsu2rvv;
  logic [`NUM_LSU-1:0]                           uop_lsu_txn_tag_valid_lsu2rvv;
  logic [`NUM_LSU-1:0]                           uop_lsu_isolated_lsu2rvv;
  logic [`NUM_LSU-1:0][`CN_OWNER_OP_SEQ_WIDTH-1:0] uop_lsu_owner_op_seq_lsu2rvv;
  logic [`NUM_LSU-1:0][`CN_SUBOP_ID_WIDTH-1:0]     uop_lsu_subop_id_lsu2rvv;
  logic [`NUM_LSU-1:0]                           uop_lsu_txn_parent_valid_lsu2rvv;
  logic [`NUM_LSU-1:0]                     uop_lsu_ready_rvv2lsu;

  logic                                    rvv_idle;
  logic [CTX-1:0][5:0]                     lsu_inflight_cnt_o;
  logic [CTX-1:0]                          lsu_stale_gen_drop_o;
  logic                                    lsu_unmatched_rsp_o;
  logic [CTX-1:0]                          rob_empty_ctx_o;
  ROB2RT_t [`NUM_RT_UOP+`NUM_DE_INST-1:0]  rd_rob2rt_o;
  logic    [`NUM_RT_UOP+`NUM_DE_INST-1:0]  rd_valid_rob2rt_o;
  logic [`NUM_RT_UOP-1:0]                  cn_flags_valid_o;
  logic [`NUM_RT_UOP-1:0][`ROB_TAG_WIDTH-1:0] cn_flags_tag_o;
  logic [`NUM_RT_UOP-1:0][`CN_OWNER_ID_WIDTH-1:0] cn_flags_owner_o;
  logic [`NUM_RT_UOP-1:0][4:0]             cn_fflags_o;
  logic [`NUM_RT_UOP-1:0][`VCSR_VXSAT_WIDTH-1:0] cn_vxsat_o;
  logic [CTX-1:0][4:0]                     cn_ctx_fflags_o;
  logic [CTX-1:0]                          cn_ctx_vxsat_o;
  logic [CTX-1:0]                          ctx_fcsr_wr_valid;
  logic [CTX-1:0][4:0]                     ctx_fcsr_wr_fflags;
  logic [CTX-1:0]                          ctx_fcsr_wr_vxsat;

`ifdef ZVT_ON
  logic                                    uop_vme2lsu_valid;
  logic [127:0]                            uop_vme2lsu_data;
  logic                                    uop_vme2lsu_ready;
  logic [`CN_OWNER_ID_WIDTH-1:0]           uop_vme2lsu_owner_id;
  logic [`ROB_TAG_WIDTH-1:0]               uop_vme2lsu_rob_tag;
  logic [`ROB_DEPTH_WIDTH-1:0]             uop_vme2lsu_rob_entry;
  logic [`CN_FLUSH_GEN_WIDTH-1:0]          uop_vme2lsu_flush_gen;
  logic [15:0]                             uop_vme2lsu_ctx_gen;
  logic                                    uop_lsu2vme_valid;
  logic [127:0]                            uop_lsu2vme_data;
  logic                                    uop_lsu2vme_ready;
  logic [`CN_OWNER_ID_WIDTH-1:0]           uop_lsu2vme_owner_id;
  logic [`ROB_TAG_WIDTH-1:0]               uop_lsu2vme_rob_tag;
  logic [`ROB_DEPTH_WIDTH-1:0]             uop_lsu2vme_rob_entry;
  logic [`CN_FLUSH_GEN_WIDTH-1:0]          uop_lsu2vme_flush_gen;
  logic [15:0]                             uop_lsu2vme_ctx_gen;
  logic                                    uop_lsu2vme_txn_tag_valid;
  logic                                    uop_lsu2vme_isolated;
  logic [`CN_OWNER_OP_SEQ_WIDTH-1:0]       uop_lsu2vme_owner_op_seq;
  logic [`CN_SUBOP_ID_WIDTH-1:0]           uop_lsu2vme_subop_id;
  logic                                    uop_lsu2vme_txn_parent_valid;
  logic                                    vme_lsu_owner_err_o;
  logic                                    vmeRtVld_o;
  VMERT_t                                  vmeRt_o;
  logic                                    vmeRtRdy_i;
`endif

  RvvCore #(
    .N             (N),
    .CONTEXT_COUNT (CTX),
    .CTX_BITS      (CTX_BITS)
  ) dut (
    .clk                            (clk),
    .rstn                           (rstn),
    .ctx_select                     (ctx_select),
    .ctx_reset                      (ctx_reset),
    .vstart_update_valid            (vstart_update_valid),
    .vstart_update_data             (vstart_update_data),
    .vxrm                           (vxrm),
    .vxsat                          (vxsat),
    .frm                            (frm),
    .flush                          (flush),
    .ctx_flush                      (ctx_flush),
    .ctx_cancel                     (ctx_cancel),
    .ctx_gen                        (ctx_gen),
    .inst_valid                     (inst_valid),
    .inst_data                      (inst_data),
    .inst_ready                     (inst_ready),
    .reg_read_valid                 (reg_read_valid),
    .reg_read_data                  (reg_read_data),
    .freg_read_data                 (freg_read_data),
    .async_rd_valid                 (async_rd_valid),
    .async_rd_addr                  (async_rd_addr),
    .async_rd_data                  (async_rd_data),
    .async_rd_tag                   (async_rd_tag),
    .async_rd_ready                 (async_rd_ready),
    .async_frd_ready                (1'b1),
    .uop_lsu_valid_rvv2lsu          (uop_lsu_valid_rvv2lsu),
    .uop_lsu_vregfile_valid_rvv2lsu (uop_lsu_vregfile_valid_rvv2lsu),
    .uop_lsu_vregfile_addr_rvv2lsu  (uop_lsu_vregfile_addr_rvv2lsu),
    .uop_lsu_vregfile_data_rvv2lsu  (uop_lsu_vregfile_data_rvv2lsu),
    .uop_lsu_v0_valid_rvv2lsu       (uop_lsu_v0_valid_rvv2lsu),
    .uop_lsu_v0_data_rvv2lsu        (uop_lsu_v0_data_rvv2lsu),
    .uop_lsu_ready_lsu2rvv          (uop_lsu_ready_lsu2rvv),
    .uop_lsu_ctx_ready_lsu2rvv      (uop_lsu_ctx_ready_lsu2rvv),
    .uop_lsu_owner_id_rvv2lsu       (uop_lsu_owner_id_rvv2lsu),
    .uop_lsu_rob_tag_rvv2lsu        (uop_lsu_rob_tag_rvv2lsu),
    .uop_lsu_rob_entry_rvv2lsu      (uop_lsu_rob_entry_rvv2lsu),
    .uop_lsu_flush_gen_rvv2lsu      (uop_lsu_flush_gen_rvv2lsu),
    .uop_lsu_ctx_gen_rvv2lsu        (uop_lsu_ctx_gen_rvv2lsu),
    .uop_lsu_is_store_rvv2lsu       (uop_lsu_is_store_rvv2lsu),
    .uop_lsu_valid_lsu2rvv          (uop_lsu_valid_lsu2rvv),
    .uop_lsu_addr_lsu2rvv           (uop_lsu_addr_lsu2rvv),
    .uop_lsu_wdata_lsu2rvv          (uop_lsu_wdata_lsu2rvv),
    .uop_lsu_last_lsu2rvv           (uop_lsu_last_lsu2rvv),
    .uop_lsu_ff_tail_index_lsu2rvv  (uop_lsu_ff_tail_index_lsu2rvv),
    .uop_lsu_owner_id_lsu2rvv       (uop_lsu_owner_id_lsu2rvv),
    .uop_lsu_rob_entry_lsu2rvv      (uop_lsu_rob_entry_lsu2rvv),
    .uop_lsu_flush_gen_lsu2rvv      (uop_lsu_flush_gen_lsu2rvv),
    .uop_lsu_ctx_gen_lsu2rvv        (uop_lsu_ctx_gen_lsu2rvv),
    .uop_lsu_txn_tag_valid_lsu2rvv  (uop_lsu_txn_tag_valid_lsu2rvv),
    .uop_lsu_isolated_lsu2rvv       (uop_lsu_isolated_lsu2rvv),
    .uop_lsu_owner_op_seq_lsu2rvv   (uop_lsu_owner_op_seq_lsu2rvv),
    .uop_lsu_subop_id_lsu2rvv       (uop_lsu_subop_id_lsu2rvv),
    .uop_lsu_txn_parent_valid_lsu2rvv (uop_lsu_txn_parent_valid_lsu2rvv),
    .uop_lsu_ready_rvv2lsu          (uop_lsu_ready_rvv2lsu),
    .vcsr_ready                     (1'b1),
    .rvv_idle                       (rvv_idle),
    .rd_rob2rt_o                    (rd_rob2rt_o),
    .rd_valid_rob2rt_o              (rd_valid_rob2rt_o),
    .cn_flags_valid_o               (cn_flags_valid_o),
    .cn_flags_tag_o                 (cn_flags_tag_o),
    .cn_flags_owner_o               (cn_flags_owner_o),
    .cn_fflags_o                    (cn_fflags_o),
    .cn_vxsat_o                     (cn_vxsat_o),
    .cn_ctx_fflags_o                (cn_ctx_fflags_o),
    .cn_ctx_vxsat_o                 (cn_ctx_vxsat_o),
    .ctx_fcsr_wr_valid              (ctx_fcsr_wr_valid),
    .ctx_fcsr_wr_fflags             (ctx_fcsr_wr_fflags),
    .ctx_fcsr_wr_vxsat              (ctx_fcsr_wr_vxsat),
    .lsu_inflight_cnt_o             (lsu_inflight_cnt_o),
    .lsu_stale_gen_drop_o           (lsu_stale_gen_drop_o),
    .lsu_unmatched_rsp_o            (lsu_unmatched_rsp_o),
    .rob_empty_ctx_o                (rob_empty_ctx_o)
`ifdef ZVT_ON
    ,.uop_vme2lsu_valid             (uop_vme2lsu_valid),
    .uop_vme2lsu_data               (uop_vme2lsu_data),
    .uop_vme2lsu_ready              (uop_vme2lsu_ready),
    .uop_vme2lsu_owner_id           (uop_vme2lsu_owner_id),
    .uop_vme2lsu_rob_tag            (uop_vme2lsu_rob_tag),
    .uop_vme2lsu_rob_entry          (uop_vme2lsu_rob_entry),
    .uop_vme2lsu_flush_gen          (uop_vme2lsu_flush_gen),
    .uop_vme2lsu_ctx_gen            (uop_vme2lsu_ctx_gen),
    .uop_lsu2vme_valid              (uop_lsu2vme_valid),
    .uop_lsu2vme_data               (uop_lsu2vme_data),
    .uop_lsu2vme_ready              (uop_lsu2vme_ready),
    .uop_lsu2vme_owner_id           (uop_lsu2vme_owner_id),
    .uop_lsu2vme_rob_tag            (uop_lsu2vme_rob_tag),
    .uop_lsu2vme_rob_entry          (uop_lsu2vme_rob_entry),
    .uop_lsu2vme_flush_gen          (uop_lsu2vme_flush_gen),
    .uop_lsu2vme_ctx_gen            (uop_lsu2vme_ctx_gen),
    .uop_lsu2vme_txn_tag_valid      (uop_lsu2vme_txn_tag_valid),
    .uop_lsu2vme_isolated           (uop_lsu2vme_isolated),
    .uop_lsu2vme_owner_op_seq       (uop_lsu2vme_owner_op_seq),
    .uop_lsu2vme_subop_id           (uop_lsu2vme_subop_id),
    .uop_lsu2vme_txn_parent_valid   (uop_lsu2vme_txn_parent_valid),
    .vme_lsu_owner_err_o            (vme_lsu_owner_err_o),
    .vmeRtVld_o                     (vmeRtVld_o),
    .vmeRt_o                        (vmeRt_o),
    .vmeRtRdy_i                     (vmeRtRdy_i)
`endif
  );

  // --- REAL C031 lsu_mslot + C029 l1_bank ---
  logic [CTX-1:0]  lsu_req_valid, lsu_req_ready;
  request_t        lsu_req [CTX];
  logic [CTX-1:0]  lsu_rsp_valid, lsu_rsp_ready;
  completion_t     lsu_rsp [CTX];
  logic [CTX-1:0]  lsu_cancel;
  logic [15:0]     lsu_cancel_gen [CTX];
  logic            cfg_valid, cfg_ready, cfg_reject;
  logic [31:0]     cfg_ctx;
  logic [15:0]     cfg_gen;
  window_t         cfg_win [SLOT_COUNT];
  logic [31:0]     lsu_outstanding [CTX];
  logic [63:0]     lsu_accepted [CTX];
  logic [63:0]     lsu_terminal [CTX];
  logic            lsu_inv_err;
  cache_port_request_t  cp_req = '0;
  cache_request_t       cache_req [CTX];
  cache_response_t      cache_rsp [CTX];
  spm_request_t         spm_req [CTX];

  lsu_mslot #(
    .CONTEXT_COUNT (CTX),
    .WINDOW_COUNT  (SLOT_COUNT)
  ) u_c031_lsu (
    .clk                 (clk),
    .rst_n               (rstn),
    .req_valid_i         (lsu_req_valid),
    .req_ready_o         (lsu_req_ready),
    .req_i               (lsu_req),
    .rsp_valid_o         (lsu_rsp_valid),
    .rsp_ready_i         (lsu_rsp_ready),
    .rsp_o               (lsu_rsp),
    .cancel_i            (lsu_cancel),
    .cancel_generation_i (lsu_cancel_gen),
    .config_valid_i      (cfg_valid),
    .config_ready_o      (cfg_ready),
    .config_reject_o     (cfg_reject),
    .config_context_i    (cfg_ctx),
    .config_generation_i (cfg_gen),
    .config_windows_i    (cfg_win),
    .issue_enable_i      (1'b1),
    .cp_i                (cp_req),
    .cp_o                (),
    .cache_quiescent_i   (1'b1),
    .profile_valid_i     (1'b0),
    .profile_index_i     ('0),
    .profile_generation_i('0),
    .profile_ack_o       (),
    .profile_reject_o    (),
    .bank_profile_o      (),
    .cache_req_valid_o   (),
    .cache_req_ready_i   ('1),
    .cache_req_o         (cache_req),
    .cache_rsp_valid_i   ('0),
    .cache_rsp_ready_o   (),
    .cache_rsp_i         (cache_rsp),
    .spm_req_i           (spm_req),
    .spm_rsp_o           (),
    .vec_req_valid_i     ('0),
    .vec_req_ready_o     (),
    .vec_req_i           (),
    .vec_rsp_valid_o     (),
    .vec_rsp_ready_i     ('0),
    .vec_rsp_o           (),
    .vec_accepted_o      (),
    .vec_terminal_o      (),
    .vec_fault_o         (),
    .vec_busy_o          (),
    .inv_valid_i         ('0),
    .inv_ready_o         (),
    .inv_bank_i          ('0),
    .inv_addr_i          ('0),
    .inv_len_i           ('0),
    .inv_ack_o           (),
    .inv_rej_o           (),
    .inv_rej_code_o      (),
    .outstanding_o       (lsu_outstanding),
    .accepted_o          (lsu_accepted),
    .terminal_o          (lsu_terminal),
    .wait_bank_o         (),
    .wait_mshr_o         (),
    .stale_o             (),
    .spm_accepted_o      (),
    .spm_terminal_o      (),
    .bank_busy_o         (),
    .invariant_error_o   (lsu_inv_err)
  );

  // 1-cycle operand feed matching RvvFrontEnd timing
  always_ff @(posedge clk or negedge rstn) begin
    if (!rstn) begin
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

  // --- White-box FALU & ROB-commit effective-element monitors ---
  int cyc = 0;
  bit mon_en = 1'b0;
  int falu_first_issue_cyc, falu_last_res_cyc;
  int falu_dual_issue_cyc;
  int falu_unit_issues [2];
  int falu_unit_transfers [2];
  int falu_unit_grants [2];
  int falu_rs_pops;
  int rob_eff_elems_ctx [2];
  int rob_vrf_uops_ctx [2];
  int rob_cancel_uops_ctx [2];
  logic [127:0] vrf_shadow [2][32];
  bit           vrf_written [2][32];
  bit           mem_mon_en;
  int           rvv_lsu_pending [2];
  int           mem_lsu_both_inflight_cyc;
  int           mem_rvv_both_inflight_cyc;

  always @(posedge clk) begin
    if (!rstn) begin
      cyc <= 0;
    end else begin
      cyc <= cyc + 1;
      if (mem_mon_en) begin
        if ((lsu_outstanding[0] > 0) && (lsu_outstanding[1] > 0))
          mem_lsu_both_inflight_cyc <= mem_lsu_both_inflight_cyc + 1;
        if ((rvv_lsu_pending[0] > 0) && (rvv_lsu_pending[1] > 0))
          mem_rvv_both_inflight_cyc <= mem_rvv_both_inflight_cyc + 1;
      end
      if (mon_en) begin
        automatic logic [1:0] qv = dut.backend.u_falu.falu_uop_vld;
        automatic logic [1:0] pv = dut.backend.pop_falu2rs;
        automatic logic [1:0] rv = dut.backend.res_valid_falu & dut.backend.res_ready_falu;
        automatic logic [1:0] av = dut.backend.grant_arb[`NUM_PU-1:`NUM_PU-`NUM_FALU];
        if (|qv) begin
          if (falu_first_issue_cyc < 0) falu_first_issue_cyc <= cyc;
          if (qv == 2'b11) falu_dual_issue_cyc <= falu_dual_issue_cyc + 1;
          for (int k = 0; k < 2; k++) begin
            if (qv[k]) falu_unit_issues[k] <= falu_unit_issues[k] + 1;
          end
        end
        if (|pv) falu_rs_pops <= falu_rs_pops + int'(pv[0]) + int'(pv[1]);
        for (int k = 0; k < 2; k++) begin
          if (rv[k]) begin
            falu_unit_transfers[k] <= falu_unit_transfers[k] + 1;
            falu_last_res_cyc <= cyc;
          end
          if (av[k]) falu_unit_grants[k] <= falu_unit_grants[k] + 1;
        end
        // Track exact committed active elements directly from ROB->RT handshakes
        begin
          automatic int inc_eff [2]  = '{0, 0};
          automatic int inc_uops [2] = '{0, 0};
          automatic int inc_canc [2] = '{0, 0};
          for (int j = 0; j < `NUM_RT_UOP; j++) begin
            if (dut.backend.rd_valid_rob2rt[j] && dut.backend.rd_ready_rt2rob[j]) begin
              automatic ROB2RT_t r = dut.backend.rd_rob2rt[j];
              automatic int oc = int'(r.owner_id);
              if (r.cancelled) begin
                inc_canc[oc] += 1;
              end
              // Capture real RT->VRF writes (includes mutant visibility when cancel guard is dropped)
              if (dut.backend.wr_valid_rt2vrf[j]) begin
                automatic RT2VRF_t w = dut.backend.wr_data_rt2vrf[j];
                automatic int woc = int'(w.owner_id);
                automatic int active_bytes = 0;
                automatic int sew_bytes = 4;
                if (r.vector_csr.sew == SEW8) sew_bytes = 1;
                else if (r.vector_csr.sew == SEW16) sew_bytes = 2;
                else sew_bytes = 4;
                for (int b = 0; b < `VLENB; b++) begin
                  if (w.rt_strobe[b]) begin
                    vrf_shadow[woc][w.rt_index][b*8 +: 8] <= w.rt_data[b*8 +: 8];
                    active_bytes++;
                  end
                end
                vrf_written[woc][w.rt_index] <= 1'b1;
                inc_eff[woc]  += (active_bytes / sew_bytes);
                inc_uops[woc] += 1;
              end
            end
          end
          for (int c = 0; c < 2; c++) begin
            rob_cancel_uops_ctx[c] <= rob_cancel_uops_ctx[c] + inc_canc[c];
            rob_eff_elems_ctx[c]   <= rob_eff_elems_ctx[c] + inc_eff[c];
            rob_vrf_uops_ctx[c]    <= rob_vrf_uops_ctx[c] + inc_uops[c];
          end
        end
      end
    end
  end

  task automatic reset_monitors();
    falu_first_issue_cyc = -1;
    falu_last_res_cyc    = -1;
    falu_dual_issue_cyc  = 0;
    falu_rs_pops         = 0;
    mem_mon_en           = 1'b0;
    mem_lsu_both_inflight_cyc = 0;
    mem_rvv_both_inflight_cyc = 0;
    for (int k = 0; k < 2; k++) begin
      rvv_lsu_pending[k]     = 0;
      falu_unit_issues[k]    = 0;
      falu_unit_transfers[k] = 0;
      falu_unit_grants[k]    = 0;
      rob_eff_elems_ctx[k]   = 0;
      rob_vrf_uops_ctx[k]    = 0;
      rob_cancel_uops_ctx[k] = 0;
      for (int r = 0; r < 32; r++) begin
        vrf_shadow[k][r]  = '0;
        vrf_written[k][r] = 1'b0;
      end
    end
  endtask

  task automatic tick();
    @(posedge clk);
    #1;
  endtask

  // Encoders
  function automatic logic [24:0] enc_vsetivli(input logic [9:0] zimm10, input logic [4:0] uimm5);
    return {2'b11, zimm10, uimm5, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_vmv_v_x(input logic [4:0] vd);
    return {6'b010111, 1'b1, 5'd0, 5'd1, 3'b100, vd};
  endfunction
  function automatic logic [24:0] enc_vfadd_vv(
    input logic [4:0] vd, input logic [4:0] vs2, input logic [4:0] vs1, input logic vm = 1'b1
  );
    return {6'b000000, vm, vs2, vs1, 3'b001, vd};
  endfunction
  function automatic logic [24:0] enc_vfmul_vv(
    input logic [4:0] vd, input logic [4:0] vs2, input logic [4:0] vs1, input logic vm = 1'b1
  );
    return {6'b100100, vm, vs2, vs1, 3'b001, vd};
  endfunction
  function automatic logic [24:0] enc_vfdiv_vf(
    input logic [4:0] vd, input logic [4:0] vs2, input logic vm = 1'b1
  );
    return {6'b100000, vm, vs2, 5'd1, 3'b101, vd};
  endfunction
  function automatic logic [24:0] enc_vle32_v(input logic [4:0] vd, input logic vm = 1'b1);
    return {3'b000, 1'b0, 2'b00, vm, 5'd0, 5'd1, 3'b110, vd};
  endfunction
  function automatic logic [24:0] enc_vse32_v(input logic [4:0] vs3, input logic vm = 1'b1);
    return {3'b000, 1'b0, 2'b00, vm, 5'd0, 5'd1, 3'b110, vs3};
  endfunction
  function automatic logic [24:0] enc_msetmtype();
    return {7'b1000010, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_msettn(input logic [4:0] rd);
    return {7'b1000100, 3'b000, 2'b00, 5'd1, 3'b111, rd};
  endfunction
  function automatic logic [24:0] enc_vtzero(input logic [3:0] tile);
    return {6'b010000, 1'b1, 5'b11110, 5'd0, 3'b110, {tile, 1'b0}};
  endfunction
  function automatic logic [24:0] enc_vtse32();
    return {3'b010, 3'b100, 1'b1, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [31:0] mk_tss(input logic [3:0] tile, input logic pat, input logic [3:0] idx);
    return {1'b0, tile, 2'b00, pat, 20'd0, idx};
  endfunction

  // Real C031 lsu_mslot helpers
  int seq_num [2];

  task automatic c031_config_ctx(input int c, input logic [15:0] gen, input logic [31:0] base);
    int g = 0;
    cfg_ctx = 32'(c);
    cfg_gen = gen;
    for (int s = 0; s < SLOT_COUNT; s++) cfg_win[s] = '0;
    cfg_win[0].valid        = 1'b1;
    cfg_win[0].readable     = 1'b1;
    cfg_win[0].writable     = 1'b1;
    cfg_win[0].cached       = 1'b0;
    cfg_win[0].base         = base;
    cfg_win[0].size         = 32'h0000_1000;
    cfg_win[0].spm_base     = base;
    cfg_win[0].stripe_bytes = 32'd64;
    cfg_valid = 1'b1;
    while (!cfg_ready && g < 50) begin tick(); g++; end
    tick();
    cfg_valid = 1'b0;
    tick();
    if (cfg_reject) $fatal(1, "AT06_ASSERT C031_CFG c031 window rejected for ctx %0d", c);
  endtask

  task automatic c031_word_op(
    input  int          c,
    input  logic [15:0] gen,
    input  logic        is_write,
    input  logic [31:0] addr,
    input  logic [31:0] wdata,
    input  logic [2:0]  bc,
    output logic [31:0] rdata,
    output logic [1:0]  fstate
  );
    int guard = 0;
    seq_num[c]++;
    lsu_req[c]                      = '0;
    lsu_req[c].owner.ctx_slot       = 32'(c);
    lsu_req[c].owner.ctx_generation = gen;
    lsu_req[c].owner.owner_op_seq   = 32'(seq_num[c]);
    lsu_req[c].owner.subop_id       = 8'd0;
    lsu_req[c].address              = addr;
    lsu_req[c].data                 = wdata;
    lsu_req[c].byte_count           = bc;
    lsu_req[c].write                = is_write;
    lsu_req_valid[c]                = 1'b1;
    while (!lsu_req_ready[c] && guard < 100) begin tick(); guard++; end
    tick();
    lsu_req_valid[c] = 1'b0;
    guard = 0;
    lsu_rsp_ready[c] = 1'b1;
    while (!lsu_rsp_valid[c] && guard < 100) begin tick(); guard++; end
    rdata  = lsu_rsp[c].data;
    fstate = lsu_rsp[c].final_state;
    tick();
    lsu_rsp_ready[c] = 1'b0;
  endtask

  task automatic c031_vec_store(
    input int           c,
    input logic [15:0]  gen,
    input logic [31:0]  base_addr,
    input logic [127:0] data,
    input logic [15:0]  byte_mask
  );
    logic [31:0] dummy;
    logic [1:0]  fs;
    for (int lane = 0; lane < 4; lane++) begin
      logic [3:0] lm = byte_mask[lane*4 +: 4];
      if (lm == 4'hF) begin
        c031_word_op(c, gen, 1'b1, base_addr + lane*4, data[lane*32 +: 32], 3'd4, dummy, fs);
      end else begin
        for (int b = 0; b < 4; b++) begin
          if (lm[b]) begin
            c031_word_op(c, gen, 1'b1, base_addr + lane*4 + b,
                         {24'd0, data[(lane*4+b)*8 +: 8]}, 3'd1, dummy, fs);
          end
        end
      end
    end
  endtask

  task automatic c031_vec_load(
    input  int           c,
    input  logic [15:0]  gen,
    input  logic [31:0]  base_addr,
    output logic [127:0] data
  );
    logic [31:0] w;
    logic [1:0]  fs;
    data = '0;
    for (int lane = 0; lane < 4; lane++) begin
      c031_word_op(c, gen, 1'b0, base_addr + lane*4, 32'd0, 3'd4, w, fs);
      data[lane*32 +: 32] = w;
    end
  endtask

  // Issue a paired simultaneous C031 word write on ctx0 and ctx1 so BOTH
  // Context channels are concurrently in-flight inside real lsu_mslot.
  task automatic c031_dual_word_write(
    input logic [15:0] gen0, input logic [31:0] addr0, input logic [31:0] data0,
    input logic [15:0] gen1, input logic [31:0] addr1, input logic [31:0] data1
  );
    automatic int g = 0;
    automatic bit acc0 = 1'b0, acc1 = 1'b0;
    automatic bit done0 = 1'b0, done1 = 1'b0;
    seq_num[0]++;
    seq_num[1]++;
    lsu_req[0]                      = '0;
    lsu_req[0].owner.ctx_slot       = 32'd0;
    lsu_req[0].owner.ctx_generation = gen0;
    lsu_req[0].owner.owner_op_seq   = 32'(seq_num[0]);
    lsu_req[0].owner.subop_id       = 8'd0;
    lsu_req[0].address              = addr0;
    lsu_req[0].data                 = data0;
    lsu_req[0].byte_count           = 3'd4;
    lsu_req[0].write                = 1'b1;

    lsu_req[1]                      = '0;
    lsu_req[1].owner.ctx_slot       = 32'd1;
    lsu_req[1].owner.ctx_generation = gen1;
    lsu_req[1].owner.owner_op_seq   = 32'(seq_num[1]);
    lsu_req[1].owner.subop_id       = 8'd0;
    lsu_req[1].address              = addr1;
    lsu_req[1].data                 = data1;
    lsu_req[1].byte_count           = 3'd4;
    lsu_req[1].write                = 1'b1;

    lsu_req_valid[0] = 1'b1;
    lsu_req_valid[1] = 1'b1;
    lsu_rsp_ready[0] = 1'b0;
    lsu_rsp_ready[1] = 1'b0;
    while ((!acc0 || !acc1) && g < 100) begin
      automatic bit f0 = lsu_req_valid[0] && lsu_req_ready[0];
      automatic bit f1 = lsu_req_valid[1] && lsu_req_ready[1];
      tick();
      if (f0) begin acc0 = 1'b1; lsu_req_valid[0] = 1'b0; end
      if (f1) begin acc1 = 1'b1; lsu_req_valid[1] = 1'b0; end
      g++;
    end
    lsu_req_valid = '0;
    if (!acc0 || !acc1) $fatal(1, "AT06_ASSERT CONCURRENT_MEM c031 dual req timeout");
    // Hold response ready for one edge while both accepted requests reside in lsu_mslot
    tick();
    g = 0;
    lsu_rsp_ready[0] = 1'b1;
    lsu_rsp_ready[1] = 1'b1;
    while ((!done0 || !done1) && g < 100) begin
      automatic bit r0 = lsu_rsp_valid[0] && lsu_rsp_ready[0];
      automatic bit r1 = lsu_rsp_valid[1] && lsu_rsp_ready[1];
      if (r0 && (lsu_rsp[0].final_state != COMPLETED))
        $fatal(1, "AT06_ASSERT CONCURRENT_MEM ctx0 store fault state=%0d", lsu_rsp[0].final_state);
      if (r1 && (lsu_rsp[1].final_state != COMPLETED))
        $fatal(1, "AT06_ASSERT CONCURRENT_MEM ctx1 store fault state=%0d", lsu_rsp[1].final_state);
      tick();
      if (r0) begin done0 = 1'b1; lsu_rsp_ready[0] = 1'b0; end
      if (r1) begin done1 = 1'b1; lsu_rsp_ready[1] = 1'b0; end
      g++;
    end
    lsu_rsp_ready = '0;
    if (!done0 || !done1) $fatal(1, "AT06_ASSERT CONCURRENT_MEM c031 dual rsp timeout");
  endtask

  // Service one pending RVV->LSU beat on lane 0 via real C031 lsu_mslot
  task automatic service_one_rvv_lsu(
    input logic [31:0] addr_ctx0,
    input logic [31:0] addr_ctx1,
    input logic [4:0]  load_vd = 5'd0
  );
    int g = 0;
    while (!uop_lsu_valid_rvv2lsu[0] && g < 200) begin tick(); g++; end
    if (!uop_lsu_valid_rvv2lsu[0]) $fatal(1, "AT06_ASSERT LSU_TIMEOUT no rvv2lsu beat");
    begin
      automatic int oc = int'(uop_lsu_owner_id_rvv2lsu[0]);
      automatic logic [`ROB_DEPTH_WIDTH-1:0] re = uop_lsu_rob_entry_rvv2lsu[0];
      automatic logic [`CN_FLUSH_GEN_WIDTH-1:0] fg = uop_lsu_flush_gen_rvv2lsu[0];
      automatic logic [15:0] cg = uop_lsu_ctx_gen_rvv2lsu[0];
      automatic logic is_st = uop_lsu_is_store_rvv2lsu[0];
      automatic logic [127:0] vdata = uop_lsu_vregfile_data_rvv2lsu[0];
      automatic logic [15:0] bmask = uop_lsu_v0_valid_rvv2lsu[0] ? uop_lsu_v0_data_rvv2lsu[0] : 16'hFFFF;
      automatic logic [31:0] base = (oc == 0) ? addr_ctx0 : addr_ctx1;
      logic [127:0] rdata;
      uop_lsu_ready_lsu2rvv[0] = 1'b1;
      tick();
      uop_lsu_ready_lsu2rvv[0] = 1'b0;
      if (is_st) begin
        c031_vec_store(oc, cg, base, vdata, bmask);
      end else begin
        c031_vec_load(oc, cg, base, rdata);
      end
      uop_lsu_valid_lsu2rvv[0]         = 1'b1;
      uop_lsu_addr_lsu2rvv[0]          = is_st ? 5'd0 : load_vd;
      uop_lsu_wdata_lsu2rvv[0]         = is_st ? 128'd0 : rdata;
      uop_lsu_last_lsu2rvv[0]          = is_st;
      uop_lsu_ff_tail_index_lsu2rvv[0] = '0;
      uop_lsu_owner_id_lsu2rvv[0]      = oc[`CN_OWNER_ID_WIDTH-1:0];
      uop_lsu_rob_entry_lsu2rvv[0]     = re;
      uop_lsu_flush_gen_lsu2rvv[0]     = fg;
      uop_lsu_ctx_gen_lsu2rvv[0]       = cg;
      uop_lsu_txn_tag_valid_lsu2rvv[0] = 1'b1;
      uop_lsu_isolated_lsu2rvv[0]      = 1'b0;
      uop_lsu_txn_parent_valid_lsu2rvv[0] = 1'b0;
      g = 0;
      while (!uop_lsu_ready_rvv2lsu[0] && g < 100) begin tick(); g++; end
      tick();
      uop_lsu_valid_lsu2rvv[0] = 1'b0;
    end
  endtask

  task automatic hard_reset();
    mon_en = 1'b0;
    ctx_select = '0;
    ctx_reset = '0;
    vstart_update_valid = '0;
    vstart_update_data = '0;
    vxrm = 2'd0;
    vxsat = 1'b0;
    frm = 3'd0;
    flush = 1'b0;
    ctx_flush = '0;
    ctx_cancel = '0;
    ctx_gen[0] = 16'd1;
    ctx_gen[1] = 16'd1;
    inst_valid = '0;
    inst_data = '0;
    next_rs1 = '0;
    next_rs2 = '0;
    next_fs1 = '0;
    async_rd_ready = 1'b1;
    uop_lsu_ready_lsu2rvv = '0;
    uop_lsu_ctx_ready_lsu2rvv = '1;
    uop_lsu_valid_lsu2rvv = '0;
    uop_lsu_addr_lsu2rvv = '0;
    uop_lsu_wdata_lsu2rvv = '0;
    uop_lsu_last_lsu2rvv = '0;
    uop_lsu_ff_tail_index_lsu2rvv = '0;
    uop_lsu_owner_id_lsu2rvv = '0;
    uop_lsu_rob_entry_lsu2rvv = '0;
    uop_lsu_flush_gen_lsu2rvv = '0;
    uop_lsu_ctx_gen_lsu2rvv = '0;
    uop_lsu_txn_tag_valid_lsu2rvv = '0;
    uop_lsu_isolated_lsu2rvv = '0;
    uop_lsu_owner_op_seq_lsu2rvv = '0;
    uop_lsu_subop_id_lsu2rvv = '0;
    uop_lsu_txn_parent_valid_lsu2rvv = '0;
    ctx_fcsr_wr_valid = '0;
    ctx_fcsr_wr_fflags = '0;
    ctx_fcsr_wr_vxsat = '0;
    lsu_req_valid = '0;
    lsu_rsp_ready = '0;
    lsu_cancel = '0;
    lsu_cancel_gen[0] = 16'd1;
    lsu_cancel_gen[1] = 16'd1;
    cfg_valid = 1'b0;
    cfg_ctx = '0;
    cfg_gen = 16'd1;
    for (int s = 0; s < SLOT_COUNT; s++) cfg_win[s] = '0;
    for (int c = 0; c < CTX; c++) begin
      lsu_req[c] = '0;
      cache_rsp[c] = '0;
      spm_req[c] = '0;
      seq_num[c] = 0;
    end
`ifdef ZVT_ON
    uop_vme2lsu_ready = 1'b1;
    uop_lsu2vme_valid = 1'b0;
    uop_lsu2vme_data = '0;
    uop_lsu2vme_owner_id = '0;
    uop_lsu2vme_rob_tag = '0;
    uop_lsu2vme_rob_entry = '0;
    uop_lsu2vme_flush_gen = '0;
    uop_lsu2vme_ctx_gen = '0;
    uop_lsu2vme_txn_tag_valid = 1'b0;
    uop_lsu2vme_isolated = 1'b0;
    uop_lsu2vme_owner_op_seq = '0;
    uop_lsu2vme_subop_id = '0;
    uop_lsu2vme_txn_parent_valid = 1'b0;
    vmeRtRdy_i = 1'b1;
`endif
    reset_monitors();
    rstn = 1'b0;
    repeat (4) tick();
    rstn = 1'b1;
    tick();
    c031_config_ctx(0, 16'd1, 32'h0000_1000);
    c031_config_ctx(1, 16'd1, 32'h0000_2000);
  endtask

  task automatic issue_one(
    input int          owner,
    input logic [63:0] tag,
    input RVVOpCode    opc,
    input logic [24:0] bits,
    input logic [31:0] rs1_v = 32'd0,
    input logic [31:0] rs2_v = 32'd0,
    input logic [31:0] fs1_v = 32'd0,
    input logic [2:0]  frm_v = 3'd0
  );
    int guard = 0;
    ctx_select = owner[0];
    frm        = frm_v;
    while (!inst_ready[0] && guard < 200) begin tick(); guard++; end
    inst_valid[0]        = 1'b1;
    inst_data[0].rob_tag = {tag[63:1], owner[0]};
    inst_data[0].pc      = tag[31:0];
    inst_data[0].opcode  = opc;
    inst_data[0].bits    = bits;
    next_rs1[0]          = rs1_v;
    next_rs2[0]          = rs2_v;
    next_fs1[0]          = fs1_v;
    tick();
    inst_valid[0]        = 1'b0;
  endtask

  // Issue two instructions in one cycle on the same Context (N=4 issue port)
  task automatic issue_pair(
    input int          owner,
    input logic [63:0] tag0,
    input logic [24:0] bits0,
    input logic [63:0] tag1,
    input logic [24:0] bits1,
    input logic [2:0]  frm_v = 3'd0
  );
    int guard = 0;
    ctx_select = owner[0];
    frm        = frm_v;
    while (!(inst_ready[0] && inst_ready[1]) && guard < 200) begin tick(); guard++; end
    inst_valid[0]        = 1'b1;
    inst_data[0].rob_tag = {tag0[63:1], owner[0]};
    inst_data[0].pc      = tag0[31:0];
    inst_data[0].opcode  = RVV;
    inst_data[0].bits    = bits0;
    inst_valid[1]        = 1'b1;
    inst_data[1].rob_tag = {tag1[63:1], owner[0]};
    inst_data[1].pc      = tag1[31:0];
    inst_data[1].opcode  = RVV;
    inst_data[1].bits    = bits1;
    tick();
    inst_valid[0]        = 1'b0;
    inst_valid[1]        = 1'b0;
  endtask

  task automatic wait_idle(input int max_cyc = 400);
    int k = 0;
    while (!rvv_idle && k < max_cyc) begin tick(); k++; end
    if (!rvv_idle) $fatal(1, "AT06_ASSERT RESULT_CONSERVATION rvv_idle timeout (dropped result or deadlock)");
  endtask

  // Independent C047 oracle vectors loaded from .hex files generated by Python
  logic [31:0] vec_subA [0:31]; // 0..7=ctx0 A, 8..15=ctx0 B, 16..23=ctx0 gold, 24..31=ctx1 gold
  logic [31:0] vec_subA_c1 [0:15]; // 0..7=ctx1 A, 8..15=ctx1 B

  // Summary metrics for JSON output
  int a_window_edges, a_dual_cyc, a_u0_iss, a_u1_iss, a_u0_tr, a_u1_tr, a_u0_gr, a_u1_gr;
  int a_eff_elems_c0, a_eff_elems_c1;
  real a_eff_per_edge;
  int b_eff_c0, b_eff_c1, b_ff_c0, b_ff_c1;
  logic [31:0] b_rtz_lane0, b_rup_lane0;
  int b_lsu_both_cyc, b_rvv_both_cyc;
  int b_ev_acc [2][2];
  int b_ev_cmp [2][2];
  logic [31:0] b_ev_addr [2][2];
  logic [15:0] b_ev_mask [2][2];
  bit serial_mem_mode;
  int c_eff_c0, c_eff_c1, c_ff_c0, c_ff_c1, c_canc_c0;
  int d_hold_cycles, d_c1_eff_during_hold, d_c1_u0_during_hold, d_c1_u1_during_hold;

  initial begin
    serial_mem_mode = $test$plusargs("AT06_SERIAL_MEM");
    $readmemh("subA_c0.hex", vec_subA);
    $readmemh("subA_c1.hex", vec_subA_c1);

    // =========================================================================
    // SUBTEST A: Dual-FALU real parallelism vs queue-only / single-path ceiling
    // 16 independent e32,m2 vfadd.vv (8 ctx0 + 8 ctx1 = 32 FALU uops = 128 FP32)
    // =========================================================================
    hard_reset();
    // Seed ctx0 A (v2:v3) & B (v4:v5) and ctx1 A (v2:v3) & B (v4:v5) via real C031
    for (int i = 0; i < 4; i++) begin
      c031_vec_store(0, 16'd1, 32'h0000_1000 + i*16,
        {vec_subA[i*4+3], vec_subA[i*4+2], vec_subA[i*4+1], vec_subA[i*4+0]}, 16'hFFFF);
      c031_vec_store(1, 16'd1, 32'h0000_2000 + i*16,
        {vec_subA_c1[i*4+3], vec_subA_c1[i*4+2], vec_subA_c1[i*4+1], vec_subA_c1[i*4+0]}, 16'hFFFF);
    end
    issue_one(0, 64'h0FF0, RVV, enc_vsetivli(10'h0d0, 5'd1));
    issue_one(0, 64'h0FF4, RVV, enc_vmv_v_x(5'd0), 32'h0000_00FF);
    issue_one(1, 64'h0FF2, RVV, enc_vsetivli(10'h0d0, 5'd1));
    issue_one(1, 64'h0FF6, RVV, enc_vmv_v_x(5'd0), 32'h0000_00FF);
    issue_one(0, 64'h1000, RVV, enc_vsetivli(10'h0d1, 5'd8)); // e32,m2,vl=8
    issue_one(1, 64'h1002, RVV, enc_vsetivli(10'h0d1, 5'd8));
    issue_one(0, 64'h1010, LOAD, enc_vle32_v(5'd2, 1'b0));
    service_one_rvv_lsu(32'h0000_1000, 32'h0000_2000, 5'd2);
    service_one_rvv_lsu(32'h0000_1010, 32'h0000_2010, 5'd3);
    issue_one(0, 64'h1020, LOAD, enc_vle32_v(5'd4, 1'b0));
    service_one_rvv_lsu(32'h0000_1020, 32'h0000_2020, 5'd4);
    service_one_rvv_lsu(32'h0000_1030, 32'h0000_2030, 5'd5);
    issue_one(1, 64'h1030, LOAD, enc_vle32_v(5'd2, 1'b0));
    service_one_rvv_lsu(32'h0000_1000, 32'h0000_2000, 5'd2);
    service_one_rvv_lsu(32'h0000_1010, 32'h0000_2010, 5'd3);
    issue_one(1, 64'h1040, LOAD, enc_vle32_v(5'd4, 1'b0));
    service_one_rvv_lsu(32'h0000_1020, 32'h0000_2020, 5'd4);
    service_one_rvv_lsu(32'h0000_1030, 32'h0000_2030, 5'd5);
    wait_idle();

    reset_monitors();
    mon_en = 1'b1;
    // Issue 8 independent e32,m2 vfadd.vv on ctx0 (v6,v8,v10,v12,v14,v16,v18,v20)
    // interleaved with 8 independent e32,m2 vfadd.vv on ctx1 (v6..v20)
    for (int k = 0; k < 4; k++) begin
      automatic logic [4:0] d0 = 5'(6 + 4*k);
      automatic logic [4:0] d1 = 5'(8 + 4*k);
      issue_pair(0, 64'h1100 + k*16, enc_vfadd_vv(d0, 5'd2, 5'd4),
                    64'h1104 + k*16, enc_vfadd_vv(d1, 5'd2, 5'd4));
      issue_pair(1, 64'h1200 + k*16, enc_vfadd_vv(d0, 5'd2, 5'd4),
                    64'h1204 + k*16, enc_vfadd_vv(d1, 5'd2, 5'd4));
    end
    wait_idle();
    repeat (4) tick();
    mon_en = 1'b0;

    a_window_edges = (falu_last_res_cyc - falu_first_issue_cyc) + 1;
    a_dual_cyc     = falu_dual_issue_cyc;
    a_u0_iss       = falu_unit_issues[0];
    a_u1_iss       = falu_unit_issues[1];
    a_u0_tr        = falu_unit_transfers[0];
    a_u1_tr        = falu_unit_transfers[1];
    a_u0_gr        = falu_unit_grants[0];
    a_u1_gr        = falu_unit_grants[1];
    a_eff_elems_c0 = rob_eff_elems_ctx[0];
    a_eff_elems_c1 = rob_eff_elems_ctx[1];
    a_eff_per_edge = real'(a_eff_elems_c0 + a_eff_elems_c1) / real'(a_window_edges);

    // Conservation check (catches at06-02-result-dropped)
    if ((a_u0_iss + a_u1_iss != 32) || (a_u0_tr != a_u0_iss) || (a_u1_tr != a_u1_iss) ||
        (a_u0_gr != a_u0_iss) || (a_u1_gr != a_u1_iss) ||
        (a_eff_elems_c0 != 64) || (a_eff_elems_c1 != 64)) begin
      $fatal(1, "AT06_ASSERT RESULT_CONSERVATION iss=(%0d,%0d) tr=(%0d,%0d) gr=(%0d,%0d) eff=(%0d,%0d)",
             a_u0_iss, a_u1_iss, a_u0_tr, a_u1_tr, a_u0_gr, a_u1_gr, a_eff_elems_c0, a_eff_elems_c1);
    end
    // Bit-exact C047 VRF verification on all 8 destination pairs for both Contexts
    for (int k = 0; k < 8; k++) begin
      automatic int rlo = 6 + 2*k;
      automatic logic [127:0] gold0_lo = {vec_subA[19], vec_subA[18], vec_subA[17], vec_subA[16]};
      automatic logic [127:0] gold0_hi = {vec_subA[23], vec_subA[22], vec_subA[21], vec_subA[20]};
      automatic logic [127:0] gold1_lo = {vec_subA[27], vec_subA[26], vec_subA[25], vec_subA[24]};
      automatic logic [127:0] gold1_hi = {vec_subA[31], vec_subA[30], vec_subA[29], vec_subA[28]};
      if (!vrf_written[0][rlo] || !vrf_written[0][rlo+1] ||
          vrf_shadow[0][rlo] !== gold0_lo || vrf_shadow[0][rlo+1] !== gold0_hi) begin
        $fatal(1, "AT06_ASSERT RESULT_CONSERVATION ctx0 v%0d mismatch got=%032x/%032x exp=%032x/%032x",
               rlo, vrf_shadow[0][rlo], vrf_shadow[0][rlo+1], gold0_lo, gold0_hi);
      end
      if (!vrf_written[1][rlo] || !vrf_written[1][rlo+1] ||
          vrf_shadow[1][rlo] !== gold1_lo || vrf_shadow[1][rlo+1] !== gold1_hi) begin
        $fatal(1, "AT06_ASSERT RESULT_CONSERVATION ctx1 v%0d mismatch got=%032x/%032x exp=%032x/%032x",
               rlo, vrf_shadow[1][rlo], vrf_shadow[1][rlo+1], gold1_lo, gold1_hi);
      end
    end
    // Dual-path physical parallelism check (catches at06-01-queue-only: single FALU <= 4.0 elems/edge)
    if ((a_dual_cyc < 8) || (a_u1_iss == 0) || (a_eff_per_edge <= 4.0)) begin
      $fatal(1, "AT06_ASSERT DUAL_PATH dual_cyc=%0d u1_iss=%0d eff_per_edge=%f win=%0d",
             a_dual_cyc, a_u1_iss, a_eff_per_edge, a_window_edges);
    end
    $display("AT06_STAGE SUBTEST_A_OK dual_cyc=%0d eff_per_edge=%.4f", a_dual_cyc, a_eff_per_edge);

    // =========================================================================
    // SUBTEST B: Tail mask (v0.t + vl<VLMAX) + sNaN sentinels + distinct frm
    // (RTZ vs RUP) + distinct fflags (OF|NX vs UF|NX) + real C031 LSU
    // =========================================================================
    hard_reset();
    // ctx0: vl=5, v0=0b10101 (lanes 0,2,4 active; 1,3 masked; 5,6,7 tail)
    //   lane 0: 1.0f + 2^-24 (RTZ -> 0x3f800000, NX)
    //   lane 2: 2^127 + 2^127 (0x7f000000 + 0x7f000000 -> FLT_MAX 0x7f7fffff under RTZ, OF|NX)
    //   lane 4: 2.0f + 3.0f = 5.0f (0x40a00000, exact)
    //   lanes 1,3,5,6,7: sNaN 0x7F810000 (MUST NOT raise NV or overwrite L1!)
    c031_vec_store(0, 16'd1, 32'h0000_1000, {32'h7F810000, 32'h7F000000, 32'h7F810000, 32'h3F800000}, 16'hFFFF);
    c031_vec_store(0, 16'd1, 32'h0000_1010, {32'h7F810000, 32'h7F810000, 32'h7F810000, 32'h40000000}, 16'hFFFF);
    c031_vec_store(0, 16'd1, 32'h0000_1020, {32'h7F810000, 32'h7F000000, 32'h7F810000, 32'h33800000}, 16'hFFFF);
    c031_vec_store(0, 16'd1, 32'h0000_1030, {32'h7F810000, 32'h7F810000, 32'h7F810000, 32'h40400000}, 16'hFFFF);
    // Pre-fill ctx0 L1 output window with sentinel 0xCAFE_B000..0xCAFE_B007
    c031_vec_store(0, 16'd1, 32'h0000_1100, {32'hCAFE_B003, 32'hCAFE_B002, 32'hCAFE_B001, 32'hCAFE_B000}, 16'hFFFF);
    c031_vec_store(0, 16'd1, 32'h0000_1110, {32'hCAFE_B007, 32'hCAFE_B006, 32'hCAFE_B005, 32'hCAFE_B004}, 16'hFFFF);

    // ctx1: vl=6, v0=0b110011 (lanes 0,1,4,5 active; 2,3 masked; 6,7 tail)
    //   vfadd (RUP): lane 0 = 1.0f + 2^-24 (RUP -> 0x3f800001, NX); lane 1 = 1.0f + 2.0f = 3.0f
    //                lane 4 = 4.0f + 1.0f = 5.0f; lane 5 = 2.0f + 2.0f = 4.0f
    //   vfmul (RUP): lane 1 = 2^-126 * 2^-126 -> UF|NX (0x03) on separate vector
    //   lanes 2,3,6,7: sNaN 0x7F810000 (MUST NOT raise NV!)
    c031_vec_store(1, 16'd1, 32'h0000_2000, {32'h7F810000, 32'h7F810000, 32'h3F800000, 32'h3F800000}, 16'hFFFF);
    c031_vec_store(1, 16'd1, 32'h0000_2010, {32'h7F810000, 32'h7F810000, 32'h40000000, 32'h40800000}, 16'hFFFF);
    c031_vec_store(1, 16'd1, 32'h0000_2020, {32'h7F810000, 32'h7F810000, 32'h40000000, 32'h33800000}, 16'hFFFF);
    c031_vec_store(1, 16'd1, 32'h0000_2030, {32'h7F810000, 32'h7F810000, 32'h40000000, 32'h3F800000}, 16'hFFFF);
    c031_vec_store(1, 16'd1, 32'h0000_2040, {32'h7F810000, 32'h7F810000, 32'h00800000, 32'h3F800000}, 16'hFFFF);
    c031_vec_store(1, 16'd1, 32'h0000_2050, {32'h7F810000, 32'h7F810000, 32'h3F800000, 32'h3F800000}, 16'hFFFF);
    c031_vec_store(1, 16'd1, 32'h0000_2100, {32'hBEEF_C003, 32'hBEEF_C002, 32'hBEEF_C001, 32'hBEEF_C000}, 16'hFFFF);
    c031_vec_store(1, 16'd1, 32'h0000_2110, {32'hBEEF_C007, 32'hBEEF_C006, 32'hBEEF_C005, 32'hBEEF_C004}, 16'hFFFF);

    // Load full 8-element input vectors (including sNaN sentinels) into v2:v3, v4:v5, v8:v9
    issue_one(0, 64'h1FF0, RVV, enc_vsetivli(10'h0d0, 5'd1));
    issue_one(0, 64'h1FF4, RVV, enc_vmv_v_x(5'd0), 32'h0000_00FF);
    issue_one(1, 64'h1FF2, RVV, enc_vsetivli(10'h0d0, 5'd1));
    issue_one(1, 64'h1FF6, RVV, enc_vmv_v_x(5'd0), 32'h0000_00FF);
    issue_one(0, 64'h2000, RVV, enc_vsetivli(10'h0d1, 5'd8));
    issue_one(1, 64'h2002, RVV, enc_vsetivli(10'h0d1, 5'd8));
    issue_one(0, 64'h2010, LOAD, enc_vle32_v(5'd2, 1'b0));
    service_one_rvv_lsu(32'h0000_1000, 32'h0000_2000, 5'd2);
    service_one_rvv_lsu(32'h0000_1010, 32'h0000_2010, 5'd3);
    issue_one(0, 64'h2020, LOAD, enc_vle32_v(5'd4, 1'b0));
    service_one_rvv_lsu(32'h0000_1020, 32'h0000_2020, 5'd4);
    service_one_rvv_lsu(32'h0000_1030, 32'h0000_2030, 5'd5);
    issue_one(1, 64'h2030, LOAD, enc_vle32_v(5'd2, 1'b0));
    service_one_rvv_lsu(32'h0000_1000, 32'h0000_2000, 5'd2);
    service_one_rvv_lsu(32'h0000_1010, 32'h0000_2010, 5'd3);
    issue_one(1, 64'h2040, LOAD, enc_vle32_v(5'd4, 1'b0));
    service_one_rvv_lsu(32'h0000_1020, 32'h0000_2020, 5'd4);
    service_one_rvv_lsu(32'h0000_1030, 32'h0000_2030, 5'd5);
    issue_one(1, 64'h2050, LOAD, enc_vle32_v(5'd8, 1'b0));
    service_one_rvv_lsu(32'h0000_1040, 32'h0000_2040, 5'd8);
    service_one_rvv_lsu(32'h0000_1050, 32'h0000_2050, 5'd9);
    // Load masks into v0 (ctx0 = 0x15, ctx1 = 0x33) and configure tail VLs (5 vs 6)
    issue_one(0, 64'h2060, RVV, enc_vsetivli(10'h0d0, 5'd1));
    issue_one(0, 64'h2064, RVV, enc_vmv_v_x(5'd0), 32'h0000_0015);
    issue_one(1, 64'h2062, RVV, enc_vsetivli(10'h0d0, 5'd1));
    issue_one(1, 64'h2066, RVV, enc_vmv_v_x(5'd0), 32'h0000_0033);
    issue_one(0, 64'h2070, RVV, enc_vsetivli(10'h0d1, 5'd5)); // ctx0 vl=5
    issue_one(1, 64'h2072, RVV, enc_vsetivli(10'h0d1, 5'd6)); // ctx1 vl=6
    wait_idle();

    reset_monitors();
    mon_en = 1'b1;
    // Issue masked vfadd.vv simultaneously on ctx0 (RTZ=1) and ctx1 (RUP=3), plus ctx1 masked vfmul (UF|NX)
    issue_one(0, 64'h2100, RVV, enc_vfadd_vv(5'd6, 5'd2, 5'd4, 1'b0), 0, 0, 0, 3'd1); // 3 active lanes, RTZ, OF|NX
    issue_one(1, 64'h2102, RVV, enc_vfadd_vv(5'd6, 5'd2, 5'd4, 1'b0), 0, 0, 0, 3'd3); // 4 active lanes, RUP, NX
    issue_one(1, 64'h2106, RVV, enc_vfmul_vv(5'd10, 5'd8, 5'd8, 1'b0), 0, 0, 0, 3'd3); // 4 active lanes, RUP, UF|NX
    wait_idle();
    mon_en = 1'b0;

    b_eff_c0    = rob_eff_elems_ctx[0];
    b_eff_c1    = rob_eff_elems_ctx[1];
    b_ff_c0     = int'(cn_ctx_fflags_o[0]);
    b_ff_c1     = int'(cn_ctx_fflags_o[1]);
    b_rtz_lane0 = vrf_shadow[0][6][31:0];
    b_rup_lane0 = vrf_shadow[1][6][31:0];

    // Concurrent masked vse32.v stores through real C031 lsu_mslot into L1 bank.
    // With +AT06_SERIAL_MEM, execute strictly serially with identical outputs/fflags
    // to verify that AT06_ASSERT CONCURRENT_MEM rejects serial memory masquerade.
    mem_lsu_both_inflight_cyc = 0;
    mem_rvv_both_inflight_cyc = 0;
    rvv_lsu_pending[0] = 0;
    rvv_lsu_pending[1] = 0;
    mem_mon_en = 1'b1;
    if (serial_mem_mode) begin
      for (int oc = 0; oc < 2; oc++) begin
        issue_one(oc, (oc == 0) ? 64'h2120 : 64'h2122, STORE, enc_vse32_v(5'd6, 1'b0));
        for (int bt = 0; bt < 2; bt++) begin
          automatic logic [31:0] addr = (oc == 0) ? (32'h0000_1100 + bt*16) : (32'h0000_2100 + bt*16);
          automatic int g = 0;
          while (!uop_lsu_valid_rvv2lsu[0] && g < 200) begin tick(); g++; end
          if (!uop_lsu_valid_rvv2lsu[0]) $fatal(1, "AT06_ASSERT LSU_TIMEOUT serial beat");
          b_ev_acc[oc][bt]  = cyc;
          b_ev_addr[oc][bt] = addr;
          b_ev_mask[oc][bt] = uop_lsu_v0_valid_rvv2lsu[0] ? uop_lsu_v0_data_rvv2lsu[0] : 16'hFFFF;
          rvv_lsu_pending[oc] = 1;
          service_one_rvv_lsu(32'h0000_1100 + bt*16, 32'h0000_2100 + bt*16);
          rvv_lsu_pending[oc] = 0;
          b_ev_cmp[oc][bt] = cyc;
        end
      end
    end else begin
      automatic logic [`ROB_DEPTH_WIDTH-1:0]    q_re   [2][2];
      automatic logic [`CN_FLUSH_GEN_WIDTH-1:0] q_fg   [2][2];
      automatic logic [15:0]                    q_cg   [2][2];
      automatic logic [127:0]                   q_data [2][2];
      automatic logic [15:0]                    q_mask [2][2];
      automatic logic [31:0]                    q_addr [2][2];
      automatic int                             q_cnt  [2] = '{0, 0};
      automatic logic [31:0]                    w_addr [2][8];
      automatic logic [31:0]                    w_data [2][8];
      automatic logic [15:0]                    w_gen  [2][8];
      automatic int                             w_cnt  [2] = '{0, 0};
      automatic int                             total_got = 0;
      automatic int                             g = 0;
      // 1. Issue BOTH Contexts' masked vse32.v back-to-back before servicing any beat.
      issue_one(0, 64'h2120, STORE, enc_vse32_v(5'd6, 1'b0));
      issue_one(1, 64'h2122, STORE, enc_vse32_v(5'd6, 1'b0));
      // 2. Accept all 4 rvv2lsu beats while keeping BOTH Contexts simultaneously pending in RvvCore.
      while (total_got < 4 && g < 300) begin
        if (uop_lsu_valid_rvv2lsu[0]) begin
          automatic int oc = int'(uop_lsu_owner_id_rvv2lsu[0]);
          automatic int idx = q_cnt[oc];
          automatic logic [31:0] base = (oc == 0) ? (32'h0000_1100 + idx*16) : (32'h0000_2100 + idx*16);
          q_re[oc][idx]     = uop_lsu_rob_entry_rvv2lsu[0];
          q_fg[oc][idx]     = uop_lsu_flush_gen_rvv2lsu[0];
          q_cg[oc][idx]     = uop_lsu_ctx_gen_rvv2lsu[0];
          q_data[oc][idx]   = uop_lsu_vregfile_data_rvv2lsu[0];
          q_mask[oc][idx]   = uop_lsu_v0_valid_rvv2lsu[0] ? uop_lsu_v0_data_rvv2lsu[0] : 16'hFFFF;
          q_addr[oc][idx]   = base;
          b_ev_acc[oc][idx] = cyc;
          b_ev_addr[oc][idx] = base;
          b_ev_mask[oc][idx] = q_mask[oc][idx];
          q_cnt[oc]         = idx + 1;
          rvv_lsu_pending[oc] = rvv_lsu_pending[oc] + 1;
          total_got++;
          uop_lsu_ready_lsu2rvv[0] = 1'b1;
          tick();
          uop_lsu_ready_lsu2rvv[0] = 1'b0;
        end else begin
          tick();
        end
        g++;
      end
      if (q_cnt[0] != 2 || q_cnt[1] != 2)
        $fatal(1, "AT06_ASSERT CONCURRENT_MEM expected (2,2) rvv2lsu beats, got (%0d,%0d)", q_cnt[0], q_cnt[1]);
      // 3. Collect active FP32 word writes per owner and issue them CONCURRENTLY on C031 lsu_mslot.
      for (int oc = 0; oc < 2; oc++) begin
        for (int bt = 0; bt < 2; bt++) begin
          for (int lane = 0; lane < 4; lane++) begin
            if (q_mask[oc][bt][lane*4 +: 4] == 4'hF) begin
              w_addr[oc][w_cnt[oc]] = q_addr[oc][bt] + lane*4;
              w_data[oc][w_cnt[oc]] = q_data[oc][bt][lane*32 +: 32];
              w_gen[oc][w_cnt[oc]]  = q_cg[oc][bt];
              w_cnt[oc]             = w_cnt[oc] + 1;
            end
          end
        end
      end
      begin
        automatic int pair_n = (w_cnt[0] < w_cnt[1]) ? w_cnt[0] : w_cnt[1];
        for (int p = 0; p < pair_n; p++) begin
          c031_dual_word_write(w_gen[0][p], w_addr[0][p], w_data[0][p],
                               w_gen[1][p], w_addr[1][p], w_data[1][p]);
        end
        for (int p = pair_n; p < w_cnt[0]; p++) begin
          automatic logic [31:0] dummy;
          automatic logic [1:0] fs;
          c031_word_op(0, w_gen[0][p], 1'b1, w_addr[0][p], w_data[0][p], 3'd4, dummy, fs);
        end
        for (int p = pair_n; p < w_cnt[1]; p++) begin
          automatic logic [31:0] dummy;
          automatic logic [1:0] fs;
          c031_word_op(1, w_gen[1][p], 1'b1, w_addr[1][p], w_data[1][p], 3'd4, dummy, fs);
        end
      end
      // 4. Return lsu2rvv completions interleaved across owners (ctx1 beat0, ctx0 beat0, ctx1 beat1, ctx0 beat1).
      for (int step = 0; step < 4; step++) begin
        automatic int oc  = (step % 2 == 0) ? 1 : 0;
        automatic int idx = step / 2;
        automatic int rg  = 0;
        uop_lsu_valid_lsu2rvv[0]            = 1'b1;
        uop_lsu_addr_lsu2rvv[0]             = 5'd0;
        uop_lsu_wdata_lsu2rvv[0]            = 128'd0;
        uop_lsu_last_lsu2rvv[0]             = 1'b1;
        uop_lsu_ff_tail_index_lsu2rvv[0]    = '0;
        uop_lsu_owner_id_lsu2rvv[0]         = oc[`CN_OWNER_ID_WIDTH-1:0];
        uop_lsu_rob_entry_lsu2rvv[0]        = q_re[oc][idx];
        uop_lsu_flush_gen_lsu2rvv[0]        = q_fg[oc][idx];
        uop_lsu_ctx_gen_lsu2rvv[0]          = q_cg[oc][idx];
        uop_lsu_txn_tag_valid_lsu2rvv[0]    = 1'b1;
        uop_lsu_isolated_lsu2rvv[0]         = 1'b0;
        uop_lsu_txn_parent_valid_lsu2rvv[0] = 1'b0;
        while (!uop_lsu_ready_rvv2lsu[0] && rg < 100) begin tick(); rg++; end
        tick();
        uop_lsu_valid_lsu2rvv[0] = 1'b0;
        rvv_lsu_pending[oc] = rvv_lsu_pending[oc] - 1;
        b_ev_cmp[oc][idx]   = cyc;
      end
    end
    mem_mon_en = 1'b0;
    b_lsu_both_cyc = mem_lsu_both_inflight_cyc;
    b_rvv_both_cyc = mem_rvv_both_inflight_cyc;
    wait_idle();

    // Verify exact committed active elements (catches at06-03-mask-tail-leak)
    if ((b_eff_c0 != 3) || (b_eff_c1 != 8) || ((b_ff_c0 & 5'h10) != 0) || ((b_ff_c1 & 5'h10) != 0)) begin
      $fatal(1, "AT06_ASSERT MASK_TAIL eff=(%0d,%0d) exp=(3,8) fflags=(0x%02x,0x%02x)",
             b_eff_c0, b_eff_c1, b_ff_c0, b_ff_c1);
    end
    // Verify L1 masked-off & tail bytes untouched and active lanes exact
    begin
      logic [127:0] lo0, hi0, lo1, hi1;
      c031_vec_load(0, 16'd1, 32'h0000_1100, lo0);
      c031_vec_load(0, 16'd1, 32'h0000_1110, hi0);
      c031_vec_load(1, 16'd1, 32'h0000_2100, lo1);
      c031_vec_load(1, 16'd1, 32'h0000_2110, hi1);
      if ((lo0[31:0] !== 32'h3F800000) || (lo0[63:32] !== 32'hCAFE_B001) ||
          (lo0[95:64] !== 32'h7F7FFFFF) || (lo0[127:96] !== 32'hCAFE_B003) ||
          (hi0[31:0] !== 32'h40A00000) || (hi0[63:32] !== 32'hCAFE_B005) ||
          (hi0[95:64] !== 32'hCAFE_B006) || (hi0[127:96] !== 32'hCAFE_B007)) begin
        $fatal(1, "AT06_ASSERT MASK_TAIL ctx0 L1 masked store mismatch lo=%032x hi=%032x", lo0, hi0);
      end
      if ((lo1[31:0] !== 32'h3F800001) || (lo1[63:32] !== 32'h40400000) ||
          (lo1[95:64] !== 32'hBEEF_C002) || (lo1[127:96] !== 32'hBEEF_C003) ||
          (hi1[31:0] !== 32'h40A00000) || (hi1[63:32] !== 32'h40800000) ||
          (hi1[95:64] !== 32'hBEEF_C006) || (hi1[127:96] !== 32'hBEEF_C007)) begin
        $fatal(1, "AT06_ASSERT MASK_TAIL ctx1 L1 masked store mismatch lo=%032x hi=%032x", lo1, hi1);
      end
    end
    // Verify per-Context frm config isolation (RTZ vs RUP)
    if ((b_rtz_lane0 !== 32'h3F800000) || (b_rup_lane0 !== 32'h3F800001)) begin
      $fatal(1, "AT06_ASSERT CFG_OWNER rtz=0x%08x rup=0x%08x", b_rtz_lane0, b_rup_lane0);
    end
    // Verify per-Context fflags isolation (catches at06-04-flags-cross-owner)
    if ((b_ff_c0 !== 5'h05) || (b_ff_c1 !== 5'h03)) begin
      $fatal(1, "AT06_ASSERT FLAGS_OWNER ctx0=0x%02x exp=0x05 ctx1=0x%02x exp=0x03", b_ff_c0, b_ff_c1);
    end
    // Verify genuine concurrent in-flight dual-Context memory (rejects +AT06_SERIAL_MEM)
    if ((b_lsu_both_cyc == 0) || (b_rvv_both_cyc == 0)) begin
      $fatal(1, "AT06_ASSERT CONCURRENT_MEM lsu_both=%0d rvv_both=%0d (serial memory masquerade)",
             b_lsu_both_cyc, b_rvv_both_cyc);
    end
    $display("AT06_STAGE SUBTEST_B_OK eff=(%0d,%0d) ff=(0x%02x,0x%02x) both_mem=(%0d,%0d)",
             b_eff_c0, b_eff_c1, b_ff_c0, b_ff_c1, b_lsu_both_cyc, b_rvv_both_cyc);

    // =========================================================================
    // SUBTEST C: Single-Context cancel mid-flight (cancelled uops excluded from
    // effective elements, VRF and fflags; peer ctx1 completes bit-exactly)
    // =========================================================================
    hard_reset();
    issue_one(0, 64'h3000, RVV, enc_vsetivli(10'h0d0, 5'd4)); // e32,m1,vl=4
    issue_one(0, 64'h3004, RVV, enc_vmv_v_x(5'd1), 32'h3F800000); // 1.0f
    issue_one(0, 64'h3008, RVV, enc_vmv_v_x(5'd2), 32'h7F800000); // +Inf
    issue_one(0, 64'h300C, RVV, enc_vmv_v_x(5'd3), 32'hFF800000); // -Inf
    issue_one(1, 64'h3002, RVV, enc_vsetivli(10'h0d0, 5'd4));
    issue_one(1, 64'h3006, RVV, enc_vmv_v_x(5'd1), 32'h3F800000); // 1.0f
    issue_one(1, 64'h300A, RVV, enc_vmv_v_x(5'd2), 32'h33800000); // 2^-24
    wait_idle();

    reset_monitors();
    mon_en = 1'b1;
    // ctx0 slow vfdiv (DZ=0x08) followed by vfadd (+Inf+-Inf -> NV=0x10) -> stays in ROB
    issue_one(0, 64'h3100, RVV, enc_vfdiv_vf(5'd6, 5'd1), 0, 0, 32'h00000000, 3'd0);
    issue_one(0, 64'h3104, RVV, enc_vfadd_vv(5'd7, 5'd2, 5'd3), 0, 0, 0, 3'd0);
    // ctx1 concurrent independent vfadd (1.0 + 2^-24 -> RUP 0x3f800001, NX=0x01)
    issue_one(1, 64'h3102, RVV, enc_vfadd_vv(5'd6, 5'd1, 5'd2), 0, 0, 0, 3'd3);
    issue_one(1, 64'h3106, RVV, enc_vfadd_vv(5'd7, 5'd1, 5'd2), 0, 0, 0, 3'd3);
    // Wait 3 cycles so ctx0's vfdiv is in-flight inside FDIV/ROB, then cancel ctx0 ONLY
    repeat (3) tick();
    ctx_cancel[0] = 1'b1;
    tick();
    ctx_cancel[0] = 1'b0;
    wait_idle();
    mon_en = 1'b0;

    c_eff_c0  = rob_eff_elems_ctx[0];
    c_eff_c1  = rob_eff_elems_ctx[1];
    c_ff_c0   = int'(cn_ctx_fflags_o[0]);
    c_ff_c1   = int'(cn_ctx_fflags_o[1]);
    c_canc_c0 = rob_cancel_uops_ctx[0];

    if ((c_eff_c0 != 0) || (c_ff_c0 != 0) || vrf_written[0][6] || vrf_written[0][7] ||
        (c_eff_c1 != 8) || (c_ff_c1 != 5'h01) ||
        (vrf_shadow[1][6] !== {4{32'h3F800001}}) || (vrf_shadow[1][7] !== {4{32'h3F800001}})) begin
      $fatal(1, "AT06_ASSERT CANCEL_ISOLATION eff=(%0d,%0d) ff=(0x%02x,0x%02x) wr0=(%0d,%0d) c1=%032x",
             c_eff_c0, c_eff_c1, c_ff_c0, c_ff_c1, vrf_written[0][6], vrf_written[0][7], vrf_shadow[1][6]);
    end
    $display("AT06_STAGE SUBTEST_C_OK eff=(%0d,%0d) canc0=%0d", c_eff_c0, c_eff_c1, c_canc_c0);

    // =========================================================================
    // SUBTEST D: 48-cycle held unrelated VME drain (uop_vme2lsu_ready=0) MUST
    // NOT block ctx1 normal RVV FALU execution or C031 LSU completion
    // =========================================================================
    hard_reset();
    issue_one(0, 64'h4000, RVV, enc_msetmtype(), (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
    issue_one(0, 64'h4004, RVV, enc_msettn(5'd0), 32'd16);
    issue_one(0, 64'h4008, RVV, enc_vtzero(4'd0));
    issue_one(1, 64'h4002, RVV, enc_vsetivli(10'h0d1, 5'd8)); // e32,m2,vl=8
    issue_one(1, 64'h4006, RVV, enc_vmv_v_x(5'd2), 32'h3F800000); // 1.0f
    issue_one(1, 64'h400A, RVV, enc_vmv_v_x(5'd4), 32'h40000000); // 2.0f
    wait_idle();

    // Hold VME drain on ctx0 before issuing vtse32
`ifdef ZVT_ON
    uop_vme2lsu_ready = 1'b0;
    issue_one(0, 64'h4100, STORE, enc_vtse32(), 32'h0000_1200, mk_tss(4'd0, 1'b0, 4'd0));
    begin
      automatic int g = 0;
      while (!uop_vme2lsu_valid && g < 100) begin tick(); g++; end
      if (!uop_vme2lsu_valid) $fatal(1, "AT06_ASSERT VME_DRAIN_NONBLOCK vtse32 did not present uop_vme2lsu_valid");
    end
`endif

    reset_monitors();
    mon_en = 1'b1;
    // Issue 8 independent e32,m2 vfadd.vv on ctx1 DURING the held ctx0 VME drain
    for (int k = 0; k < 4; k++) begin
      automatic logic [4:0] d0 = 5'(6 + 4*k);
      automatic logic [4:0] d1 = 5'(8 + 4*k);
      issue_pair(1, 64'h4200 + k*16, enc_vfadd_vv(d0, 5'd2, 5'd4),
                    64'h4204 + k*16, enc_vfadd_vv(d1, 5'd2, 5'd4));
    end
    // Also issue a real C031 vector store on ctx1 DURING the held ctx0 VME drain
    issue_one(1, 64'h4280, STORE, enc_vse32_v(5'd6, 1'b1));
    // Advance while holding uop_vme2lsu_ready=0; service ctx1's 2 LSU beats during the hold
    begin
      automatic int hold_start_cyc = cyc;
      automatic int st_beats = 0;
      while (((cyc - hold_start_cyc) < 48 || st_beats < 2) && ((cyc - hold_start_cyc) < 200)) begin
        if (uop_lsu_valid_rvv2lsu[0] && (int'(uop_lsu_owner_id_rvv2lsu[0]) == 1) && st_beats < 2) begin
          service_one_rvv_lsu(32'h0000_1300, 32'h0000_2300 + st_beats*16);
          st_beats++;
        end else begin
          tick();
        end
      end
      d_hold_cycles = cyc - hold_start_cyc;
      if (st_beats != 2 || d_hold_cycles < 48) begin
        $fatal(1, "AT06_ASSERT VME_DRAIN_NONBLOCK ctx1 LSU store blocked during VME drain hold (beats=%0d cyc=%0d)", st_beats, d_hold_cycles);
      end
    end
    d_c1_eff_during_hold = rob_eff_elems_ctx[1];
    d_c1_u0_during_hold  = falu_unit_issues[0];
    d_c1_u1_during_hold  = falu_unit_issues[1];
    mon_en = 1'b0;

    if ((d_c1_eff_during_hold != 64) || (d_c1_u0_during_hold == 0) || (d_c1_u1_during_hold == 0) ||
        (vrf_shadow[1][6] !== {4{32'h40400000}}) || (vrf_shadow[1][7] !== {4{32'h40400000}})) begin
      $fatal(1, "AT06_ASSERT VME_DRAIN_NONBLOCK ctx1 blocked during 48c VME drain hold: eff=%0d u0=%0d u1=%0d",
             d_c1_eff_during_hold, d_c1_u0_during_hold, d_c1_u1_during_hold);
    end
    begin
      logic [127:0] st_lo, st_hi;
      c031_vec_load(1, 16'd1, 32'h0000_2300, st_lo);
      c031_vec_load(1, 16'd1, 32'h0000_2310, st_hi);
      if ((st_lo !== {4{32'h40400000}}) || (st_hi !== {4{32'h40400000}})) begin
        $fatal(1, "AT06_ASSERT VME_DRAIN_NONBLOCK ctx1 L1 store mismatch during hold");
      end
    end

    // Release ctx0 VME drain and consume all 4 vtse32 beats cleanly (vtse32 is a store: no lsu2vme rsp)
`ifdef ZVT_ON
    begin
      automatic int beats = 0;
      automatic int g = 0;
      uop_vme2lsu_ready = 1'b1;
      while (beats < 4 && g < 100) begin
        if (uop_vme2lsu_valid && uop_vme2lsu_ready) begin
          beats++;
        end
        tick();
        g++;
      end
      uop_vme2lsu_ready = 1'b0;
      if (beats != 4) $fatal(1, "AT06_ASSERT VME_DRAIN_NONBLOCK ctx0 vtse32 drain incomplete beats=%0d", beats);
    end
`endif
    wait_idle();
    $display("AT06_STAGE SUBTEST_D_OK hold=%0d c1_eff=%0d", d_hold_cycles, d_c1_eff_during_hold);

    if (lsu_inv_err || (lsu_outstanding[0] != 0) || (lsu_outstanding[1] != 0) ||
        (lsu_accepted[0] != lsu_terminal[0]) || (lsu_accepted[1] != lsu_terminal[1])) begin
      $fatal(1, "AT06_ASSERT C031_CONSERVATION inv=%0d out=(%0d,%0d)",
             lsu_inv_err, lsu_outstanding[0], lsu_outstanding[1]);
    end

    $display("AT06_UNIT_JSON_BEGIN");
    $display("{");
    $display("  \"schema\": \"cn_w3_rvv_at06_unit/v1\",");
    $display("  \"num_falu\": %0d,", `NUM_FALU);
    $display("  \"falu_rs_depth\": %0d,", `FALU_RS_DEPTH);
    $display("  \"subtest_a\": {\"window_edges\": %0d, \"dual_issue_cycles\": %0d, \"unit_issues\": [%0d, %0d], \"unit_transfers\": [%0d, %0d], \"unit_grants\": [%0d, %0d], \"effective_elements\": [%0d, %0d], \"effective_elements_per_edge\": %.6f},",
             a_window_edges, a_dual_cyc, a_u0_iss, a_u1_iss, a_u0_tr, a_u1_tr, a_u0_gr, a_u1_gr,
             a_eff_elems_c0, a_eff_elems_c1, a_eff_per_edge);
    $display("  \"subtest_b\": {\"effective_elements\": [%0d, %0d], \"fflags\": [%0d, %0d], \"rtz_lane0\": \"0x%08x\", \"rup_lane0\": \"0x%08x\", \"lsu_both_inflight_cycles\": %0d, \"rvv_both_inflight_cycles\": %0d, \"lsu_events\": [{\"ctx\": 0, \"beat\": 0, \"accept_edge\": %0d, \"complete_edge\": %0d, \"addr\": \"0x%08x\", \"byte_mask\": \"0x%04x\"}, {\"ctx\": 0, \"beat\": 1, \"accept_edge\": %0d, \"complete_edge\": %0d, \"addr\": \"0x%08x\", \"byte_mask\": \"0x%04x\"}, {\"ctx\": 1, \"beat\": 0, \"accept_edge\": %0d, \"complete_edge\": %0d, \"addr\": \"0x%08x\", \"byte_mask\": \"0x%04x\"}, {\"ctx\": 1, \"beat\": 1, \"accept_edge\": %0d, \"complete_edge\": %0d, \"addr\": \"0x%08x\", \"byte_mask\": \"0x%04x\"}]},",
             b_eff_c0, b_eff_c1, b_ff_c0, b_ff_c1, b_rtz_lane0, b_rup_lane0,
             b_lsu_both_cyc, b_rvv_both_cyc,
             b_ev_acc[0][0], b_ev_cmp[0][0], b_ev_addr[0][0], b_ev_mask[0][0],
             b_ev_acc[0][1], b_ev_cmp[0][1], b_ev_addr[0][1], b_ev_mask[0][1],
             b_ev_acc[1][0], b_ev_cmp[1][0], b_ev_addr[1][0], b_ev_mask[1][0],
             b_ev_acc[1][1], b_ev_cmp[1][1], b_ev_addr[1][1], b_ev_mask[1][1]);
    $display("  \"subtest_c\": {\"effective_elements\": [%0d, %0d], \"fflags\": [%0d, %0d], \"cancelled_uops_ctx0\": %0d},",
             c_eff_c0, c_eff_c1, c_ff_c0, c_ff_c1, c_canc_c0);
    $display("  \"subtest_d\": {\"hold_cycles\": %0d, \"ctx1_effective_elements_during_hold\": %0d, \"ctx1_falu_issues_during_hold\": [%0d, %0d]},",
             d_hold_cycles, d_c1_eff_during_hold, d_c1_u0_during_hold, d_c1_u1_during_hold);
    $display("  \"c031_conservation\": {\"inv_err\": false, \"out\": [%0d, %0d], \"acc\": [%0d, %0d], \"term\": [%0d, %0d]},",
             lsu_outstanding[0], lsu_outstanding[1], lsu_accepted[0], lsu_accepted[1], lsu_terminal[0], lsu_terminal[1]);
    $display("  \"overall_pass\": true");
    $display("}");
    $display("AT06_UNIT_JSON_END");
    $display("AT06_UNIT_PASS");
    $finish(0);
  end
endmodule
