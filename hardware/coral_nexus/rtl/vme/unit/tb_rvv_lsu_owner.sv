// C043 (W3-02) full RvvCore + real C031 lsu_mslot + real C029 l1_bank testbench — Group 3 (LSU).
// Verifies:
//   3a. RVV vse32.v (unmasked + masked v0) & vle32.v (masked v0 + unmasked) across
//       CTX=2 through REAL C031 lsu_mslot + l1_bank with explicit owner/txn/gen tags
//       and exact byte-mask preservation.
//   3b. Cross-Context backpressure (uop_lsu_ctx_ready_lsu2rvv[0]=0) and out-of-order
//       C031 completion (Context 1 finishes BEFORE Context 0): zero HoL blocking,
//       zero credit stealing, zero cross-Context contamination, exact C031 conservation.
//   3c. Zvt vtle32 / vtse32 through REAL C031 lsu_mslot + l1_bank with owner/txn/gen
//       tags across both Contexts, plus foreign-owner completion rejection
//       (vme_lsu_owner_err_o == 1, zero tile corruption).
// Paired negative mutant target: `0202-strip-lsu-rsp-owner.patch` MUST FAIL here.

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_rvv_lsu_owner;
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
  // C043 native parent-key return identity (LSU OwnerTag captured at intake)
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
  // C043 native parent-key return identity (LSU OwnerTag captured at intake)
  logic [`CN_OWNER_OP_SEQ_WIDTH-1:0]       uop_lsu2vme_owner_op_seq;
  logic [`CN_SUBOP_ID_WIDTH-1:0]           uop_lsu2vme_subop_id;
  logic                                    uop_lsu2vme_txn_parent_valid;
  logic                                    vme_lsu_owner_err_o;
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
    .uop_lsu_subop_id_lsu2rvv          (uop_lsu_subop_id_lsu2rvv),
    .uop_lsu_txn_parent_valid_lsu2rvv (uop_lsu_txn_parent_valid_lsu2rvv),
    .uop_lsu_ready_rvv2lsu          (uop_lsu_ready_rvv2lsu),
    .vcsr_ready                     (1'b1),
    .rvv_idle                       (rvv_idle),
    .rd_rob2rt_o                    (rd_rob2rt_o),
    .rd_valid_rob2rt_o              (rd_valid_rob2rt_o),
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
    .uop_lsu2vme_subop_id              (uop_lsu2vme_subop_id),
    .uop_lsu2vme_txn_parent_valid   (uop_lsu2vme_txn_parent_valid),
    .vme_lsu_owner_err_o            (vme_lsu_owner_err_o),
    .vmeRtRdy_i                     (1'b1)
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

  // 1-cycle operand feed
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

  // Counters & monitors
  int          unmatched_rsp_cnt = 0;
  int          stale_gen_cnt = 0;
  int          vme_owner_err_cnt = 0;
  logic [31:0] last_xrf [2];
  int          xrf_cnt [2];
  int          vrf_ret_cnt [2];
  logic [127:0] last_vrf_ret [2];

  always @(posedge clk) begin
    if (rstn) begin
      if (lsu_unmatched_rsp_o) unmatched_rsp_cnt <= unmatched_rsp_cnt + 1;
      if (lsu_stale_gen_drop_o[0] || lsu_stale_gen_drop_o[1]) stale_gen_cnt <= stale_gen_cnt + 1;
`ifdef ZVT_ON
      if (vme_lsu_owner_err_o) vme_owner_err_cnt <= vme_owner_err_cnt + 1;
`endif
      if (async_rd_valid && async_rd_ready) begin
        automatic int oc = int'(async_rd_tag[0]);
        last_xrf[oc] <= async_rd_data;
        xrf_cnt[oc]  <= xrf_cnt[oc] + 1;
      end
      begin
        automatic int inc0 = 0, inc1 = 0;
        for (int j = 0; j < `NUM_RT_UOP; j++) begin
          if (rd_valid_rob2rt_o[j] && rd_rob2rt_o[j].w_valid && (rd_rob2rt_o[j].w_type == VRF)) begin
            automatic int oc = int'(rd_rob2rt_o[j].owner_id);
            if (oc == 0) inc0++; else inc1++;
            last_vrf_ret[oc] <= rd_rob2rt_o[j].w_data;
          end
        end
        vrf_ret_cnt[0] <= vrf_ret_cnt[0] + inc0;
        vrf_ret_cnt[1] <= vrf_ret_cnt[1] + inc1;
      end
    end
  end

  // Encoders
  function automatic logic [24:0] enc_vsetivli_e32_m1_vl4();
    return {2'b11, 10'h0d0, 5'd4, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_vsetivli_e32_m2_vl8();
    return {2'b11, 10'h0d1, 5'd8, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_vfmul_vv(
    input logic [4:0] vd, input logic [4:0] vs2, input logic [4:0] vs1
  );
    return {6'b100100, 1'b1, vs2, vs1, 3'b001, vd};
  endfunction
  function automatic logic [24:0] enc_msetmtype();
    return {7'b1000010, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_msettn(input logic [4:0] rd);
    return {7'b1000100, 3'b000, 2'b00, 5'd1, 3'b111, rd};
  endfunction
  function automatic logic [24:0] enc_vmv_v_x(input logic [4:0] vd);
    return {6'b010111, 1'b1, 5'd0, 5'd1, 3'b100, vd};
  endfunction
  function automatic logic [24:0] enc_vmv_x_s(input logic [4:0] rd, input logic [4:0] vs2);
    return {6'b010000, 1'b1, vs2, 5'd0, 3'b010, rd};
  endfunction
  function automatic logic [24:0] enc_vle32_v(input logic [4:0] vd, input logic vm);
    return {3'b000, 1'b0, 2'b00, vm, 5'd0, 5'd1, 3'b110, vd};
  endfunction
  function automatic logic [24:0] enc_vse32_v(input logic [4:0] vs3, input logic vm);
    return {3'b000, 1'b0, 2'b00, vm, 5'd0, 5'd1, 3'b110, vs3};
  endfunction
  function automatic logic [24:0] enc_vtle32();
    return {3'b010, 3'b100, 1'b1, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_vtse32();
    return {3'b010, 3'b100, 1'b1, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [31:0] mk_tss(input logic [3:0] tile, input logic pat, input logic [3:0] idx);
    return {1'b0, tile, 2'b00, pat, 20'd0, idx};
  endfunction

  task automatic tick();
    @(posedge clk);
    #1;
  endtask

  int seq_num [2];

  // Drive a single 4-byte real C031 lsu_mslot store or load on channel c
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
    while (!lsu_req_ready[c] && guard < 100) begin
      tick();
      guard++;
    end
    tick();
    lsu_req_valid[c] = 1'b0;
    guard = 0;
    lsu_rsp_ready[c] = 1'b1;
    while (!lsu_rsp_valid[c] && guard < 100) begin
      tick();
      guard++;
    end
    rdata  = lsu_rsp[c].data;
    fstate = lsu_rsp[c].final_state;
    tick();
    lsu_rsp_ready[c] = 1'b0;
  endtask

  // Execute a 128-bit masked vector store through real C031 lsu_mslot into l1_bank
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

  // Execute a 128-bit vector load through real C031 lsu_mslot from l1_bank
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

  task automatic install_windows(input logic [15:0] gen0, input logic [15:0] gen1);
    for (int c = 0; c < CTX; c++) begin
      for (int w = 0; w < SLOT_COUNT; w++) cfg_win[w] = '0;
      cfg_win[0].valid        = 1'b1;
      cfg_win[0].readable     = 1'b1;
      cfg_win[0].writable     = 1'b1;
      cfg_win[0].cached       = 1'b0;
      cfg_win[0].base         = (c == 0) ? 32'h0000_1000 : 32'h0000_2000;
      cfg_win[0].size         = 32'h0000_1000;
      cfg_win[0].spm_base     = (c == 0) ? 32'h0000_1000 : 32'h0000_2000;
      cfg_win[0].stripe_bytes = 32'd64;
      cfg_ctx   = 32'(c);
      cfg_gen   = (c == 0) ? gen0 : gen1;
      cfg_valid = 1'b1;
      tick();
      cfg_valid = 1'b0;
      tick();
    end
  endtask

  task automatic issue_one(
    input int           owner,
    input logic [63:0]  tag,
    input RVVOpCode     opc,
    input logic [24:0]  bits,
    input logic [31:0]  rs1_v = 32'd0,
    input logic [31:0]  rs2_v = 32'd0
  );
    int guard = 0;
    ctx_select = owner[CTX_BITS-1:0];
    while (!inst_ready[0] && guard < 200) begin
      tick();
      guard++;
    end
    inst_valid[0]        = 1'b1;
    inst_data[0].rob_tag = tag;
    inst_data[0].pc      = tag[31:0];
    inst_data[0].opcode  = opc;
    inst_data[0].bits    = bits;
    next_rs1[0]          = rs1_v;
    next_rs2[0]          = rs2_v;
    tick();
    inst_valid[0]        = 1'b0;
  endtask

  task automatic send_lsu_rsp(
    input int           owner,
    input logic [3:0]   rob_e,
    input logic [3:0]   fgen,
    input logic [15:0]  cgen,
    input logic         is_store,
    input logic [4:0]   vd,
    input logic [127:0] data,
    input logic         isolated = 1'b0
  );
    int guard = 0;
    uop_lsu_valid_lsu2rvv[0]         = 1'b1;
    uop_lsu_addr_lsu2rvv[0]          = vd;
    uop_lsu_wdata_lsu2rvv[0]         = data;
    uop_lsu_last_lsu2rvv[0]          = is_store;
    uop_lsu_ff_tail_index_lsu2rvv[0] = '0;
    uop_lsu_owner_id_lsu2rvv[0]      = owner[0];
    uop_lsu_rob_entry_lsu2rvv[0]     = rob_e;
    uop_lsu_flush_gen_lsu2rvv[0]     = fgen;
    uop_lsu_ctx_gen_lsu2rvv[0]       = cgen;
    uop_lsu_txn_tag_valid_lsu2rvv[0] = 1'b1;
    uop_lsu_isolated_lsu2rvv[0]      = isolated;
    while (!uop_lsu_ready_rvv2lsu[0] && guard < 50) begin
      tick();
      guard++;
    end
    tick();
    uop_lsu_valid_lsu2rvv[0] = 1'b0;
  endtask

  // C043: 64-bit parent tag whose NativeRobIdentity slices are
  // owner_op_seq = seq, ctx_generation = 1, low bits a distinct pc.
  function automatic logic [63:0] ptag(input logic [31:0] seq, input int ctx);
    return (64'(seq) << `CN_TAG_OP_SEQ_LSB) | (64'd1 << `CN_TAG_CTX_GEN_LSB) | 64'(ctx);
  endfunction

  // Native parent-key completion: the identity an LsuV3 super-slot would
  // return from its State.owner (captured at uop intake). No microtag.
  task automatic send_lsu_rsp_parent(
    input int                                  owner,
    input logic [`CN_OWNER_OP_SEQ_WIDTH-1:0]   op_seq,
    input logic [15:0]                         cgen,
    input logic [4:0]                          vd,
    input logic [127:0]                        data,
    input logic [`CN_SUBOP_ID_WIDTH-1:0]       subop = '0
  );
    int guard = 0;
    uop_lsu_valid_lsu2rvv[0]            = 1'b1;
    uop_lsu_addr_lsu2rvv[0]             = vd;
    uop_lsu_wdata_lsu2rvv[0]            = data;
    uop_lsu_last_lsu2rvv[0]             = 1'b0;
    uop_lsu_ff_tail_index_lsu2rvv[0]    = '0;
    uop_lsu_owner_id_lsu2rvv[0]         = owner[0];
    uop_lsu_rob_entry_lsu2rvv[0]        = '0;
    uop_lsu_flush_gen_lsu2rvv[0]        = '0;
    uop_lsu_ctx_gen_lsu2rvv[0]          = cgen;
    uop_lsu_txn_tag_valid_lsu2rvv[0]    = 1'b0;
    uop_lsu_isolated_lsu2rvv[0]         = 1'b0;
    uop_lsu_owner_op_seq_lsu2rvv[0]     = op_seq;
    uop_lsu_subop_id_lsu2rvv[0]            = subop;
    uop_lsu_txn_parent_valid_lsu2rvv[0] = 1'b1;
    while (!uop_lsu_ready_rvv2lsu[0] && guard < 50) begin
      tick();
      guard++;
    end
    tick();
    uop_lsu_valid_lsu2rvv[0]            = 1'b0;
    uop_lsu_txn_parent_valid_lsu2rvv[0] = 1'b0;
  endtask

  task automatic wait_idle(input int max_cyc = 200);
    int k = 0;
    while (!rvv_idle && k < max_cyc) begin
      tick();
      k++;
    end
    repeat (4) tick();
  endtask

  task automatic hard_reset();
    ctx_select = '0; ctx_reset = '0; vstart_update_valid = '0; vstart_update_data = '0;
    vxrm = '0; vxsat = '0; frm = '0; flush = '0; ctx_flush = '0; ctx_cancel = '0;
    ctx_gen[0] = 16'd1; ctx_gen[1] = 16'd1;
    inst_valid = '0; inst_data = '0; next_rs1 = '0; next_rs2 = '0; next_fs1 = '0;
    async_rd_ready = 1'b1;
    uop_lsu_ready_lsu2rvv = '0;
    uop_lsu_ctx_ready_lsu2rvv = 2'b11;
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
`ifdef ZVT_ON
    uop_vme2lsu_ready = 1'b0;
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
`endif
    lsu_req_valid = '0; lsu_rsp_ready = '0; lsu_cancel = '0;
    lsu_cancel_gen[0] = '0; lsu_cancel_gen[1] = '0;
    for (int c = 0; c < CTX; c++) begin
      lsu_req[c] = '0; cache_rsp[c] = '0; spm_req[c] = '0;
      seq_num[c] = 0; last_xrf[c] = '0; xrf_cnt[c] = 0; vrf_ret_cnt[c] = 0; last_vrf_ret[c] = '0;
    end
    cfg_valid = 1'b0; cfg_ctx = '0; cfg_gen = '0;
    for (int w = 0; w < SLOT_COUNT; w++) cfg_win[w] = '0;
    unmatched_rsp_cnt = 0;
    stale_gen_cnt = 0;
    vme_owner_err_cnt = 0;
    rstn = 1'b0;
    repeat (4) tick();
    rstn = 1'b1;
    tick();
    install_windows(16'd1, 16'd1);
  endtask

  bit pass_3a_rvv_masked = 1'b0;
  bit pass_3b_bp_ooo     = 1'b0;
  bit pass_3c_vme_lsu    = 1'b0;
  bit pass_3d_ctx1_parent = 1'b0;
  bit pass_3e_parent_ooo  = 1'b0;
  bit pass_3f_parent_rej  = 1'b0;
  bit pass_3g_parent_stale = 1'b0;
  bit pass_3h_vme_parent  = 1'b0;
  bit pass_3i_predp_hold  = 1'b0;
  bit pass_3j_predp_foreign = 1'b0;
  logic [127:0] obs_3a_ctx0_vrf = '0;
  logic [127:0] obs_3a_ctx1_vrf = '0;
  bit           obs_3b_ctx1_first = 1'b0;
  logic [127:0] obs_3b_ctx0_vrf = '0;
  logic [127:0] obs_3b_ctx1_vrf = '0;
  logic [127:0] obs_3c_ctx0_vtse = '0;
  logic [127:0] obs_3c_ctx1_vtse = '0;
  int           obs_3c_foreign_err = 0;
  logic [127:0] obs_3d_ctx1_vrf = '0;
  logic [127:0] obs_3e_ctx0_vrf = '0;
  logic [127:0] obs_3e_ctx1_vrf = '0;
  int           obs_3f_unmatched = 0;
  int           obs_3g_stale_drops = 0;
  int           obs_3h_foreign_err = 0;
  logic [127:0] obs_3i_vrf_hi = '0;
  int           obs_3i_early_inflight = -1;
  int           obs_3i_unmatched = -1;
  logic [127:0] obs_3j_vrf_hi = '0;
  int           obs_3j_early_inflight = -1;
  int           obs_3j_unmatched = -1;
  // C031 conservation is latched at the END of case 3c (before any later
  // hard_reset wipes the mslot's accepted/terminal counters): the new
  // direct-return cases 3d.. reset the DUT, so live counters would read a
  // vacuous 0==0 at JSON time. The green criteria are unchanged.
  int           cons_acc0 = 0, cons_term0 = 0, cons_acc1 = 0, cons_term1 = 0;
  int           cons_out0 = 0, cons_out1 = 0;
  bit           cons_inv = 1'b0;

  initial begin
    // =====================================================================
    // CASE 3a: RVV unmasked + masked vse32.v & masked vle32.v via REAL C031
    // =====================================================================
    hard_reset();
    issue_one(0, 64'h1000, RVV, enc_vsetivli_e32_m1_vl4());
    issue_one(1, 64'h1001, RVV, enc_vsetivli_e32_m1_vl4());
    // Seed v0 mask on ctx0 = 4'b0101 (lanes 0 & 2 active -> byte strobe 16'h0F0F),
    // v2 = 0x1111_0000 (all lanes), v3 = 0xAAAA_5555 (overwrite masked lanes 0 & 2)
    issue_one(0, 64'h1004, RVV, enc_vmv_v_x(5'd0), 32'h0000_0005); // v0 mask = 0101
    issue_one(0, 64'h1008, RVV, enc_vmv_v_x(5'd2), 32'h1111_0000);
    issue_one(0, 64'h100C, RVV, enc_vmv_v_x(5'd3), 32'hAAAA_5555);
    // Seed ctx1 v0 = 0xF (all active), v2 = 0x2222_0000
    issue_one(1, 64'h1005, RVV, enc_vmv_v_x(5'd0), 32'h0000_000F);
    issue_one(1, 64'h1009, RVV, enc_vmv_v_x(5'd2), 32'h2222_0000);
    wait_idle();

    // 1) Unmasked vse32.v on ctx0 -> C031 @ 0x1000
    begin
      logic [3:0] r_e; logic [3:0] f_g; logic [15:0] c_g; logic [127:0] st_d; logic [15:0] st_m;
      int own, g;
      issue_one(0, 64'h1100, STORE, enc_vse32_v(5'd2, 1'b1));
      g = 0;
      while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
      own  = int'(uop_lsu_owner_id_rvv2lsu[0]);
      r_e  = uop_lsu_rob_entry_rvv2lsu[0];
      f_g  = uop_lsu_flush_gen_rvv2lsu[0];
      c_g  = uop_lsu_ctx_gen_rvv2lsu[0];
      st_d = uop_lsu_vregfile_data_rvv2lsu[0];
      uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
      c031_vec_store(own, c_g, 32'h1000, st_d, 16'hFFFF);
      send_lsu_rsp(own, r_e, f_g, c_g, 1'b1, 5'd0, '0);
      wait_idle();

      // 2) Masked vse32.v v3, (x1), v0.t on ctx0 -> byte strobe 16'h0F0F into C031 @ 0x1000!
      issue_one(0, 64'h1104, STORE, enc_vse32_v(5'd3, 1'b0));
      g = 0;
      while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
      own  = int'(uop_lsu_owner_id_rvv2lsu[0]);
      r_e  = uop_lsu_rob_entry_rvv2lsu[0];
      f_g  = uop_lsu_flush_gen_rvv2lsu[0];
      c_g  = uop_lsu_ctx_gen_rvv2lsu[0];
      st_d = uop_lsu_vregfile_data_rvv2lsu[0];
      st_m = uop_lsu_v0_valid_rvv2lsu[0] ? uop_lsu_v0_data_rvv2lsu[0] : 16'hFFFF;
      uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
      c031_vec_store(own, c_g, 32'h1000, st_d, st_m);
      send_lsu_rsp(own, r_e, f_g, c_g, 1'b1, 5'd0, '0);
      wait_idle();

      // 3) Unmasked vse32.v on ctx1 -> C031 @ 0x2000
      issue_one(1, 64'h1101, STORE, enc_vse32_v(5'd2, 1'b1));
      g = 0;
      while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
      own  = int'(uop_lsu_owner_id_rvv2lsu[0]);
      r_e  = uop_lsu_rob_entry_rvv2lsu[0];
      f_g  = uop_lsu_flush_gen_rvv2lsu[0];
      c_g  = uop_lsu_ctx_gen_rvv2lsu[0];
      st_d = uop_lsu_vregfile_data_rvv2lsu[0];
      uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
      c031_vec_store(own, c_g, 32'h2000, st_d, 16'hFFFF);
      send_lsu_rsp(own, r_e, f_g, c_g, 1'b1, 5'd0, '0);
      wait_idle();

      // 4) Load back on BOTH Contexts (ctx0 into v4, ctx1 into v4) with owner/txn tags!
      // Set ctx0 v0=0xF first so masked load writes all 4 lanes via u_lsu_rs
      issue_one(0, 64'h1108, RVV, enc_vmv_v_x(5'd0), 32'h0000_000F);
      wait_idle();
      begin
        logic [127:0] ld0, ld1;
        issue_one(0, 64'h110C, LOAD, enc_vle32_v(5'd4, 1'b0));
        g = 0; while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
        own = int'(uop_lsu_owner_id_rvv2lsu[0]); r_e = uop_lsu_rob_entry_rvv2lsu[0];
        f_g = uop_lsu_flush_gen_rvv2lsu[0]; c_g = uop_lsu_ctx_gen_rvv2lsu[0];
        uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
        c031_vec_load(own, c_g, 32'h1000, ld0);
        send_lsu_rsp(own, r_e, f_g, c_g, 1'b0, 5'd4, ld0);

        issue_one(1, 64'h110D, LOAD, enc_vle32_v(5'd4, 1'b0));
        g = 0; while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
        own = int'(uop_lsu_owner_id_rvv2lsu[0]); r_e = uop_lsu_rob_entry_rvv2lsu[0];
        f_g = uop_lsu_flush_gen_rvv2lsu[0]; c_g = uop_lsu_ctx_gen_rvv2lsu[0];
        uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
        c031_vec_load(own, c_g, 32'h2000, ld1);
        send_lsu_rsp(own, r_e, f_g, c_g, 1'b0, 5'd4, ld1);
        wait_idle();

        obs_3a_ctx0_vrf = last_vrf_ret[0];
        obs_3a_ctx1_vrf = last_vrf_ret[1];
        pass_3a_rvv_masked =
          (st_m === 16'h0F0F) &&
          (obs_3a_ctx0_vrf === {32'h1111_0000, 32'hAAAA_5555, 32'h1111_0000, 32'hAAAA_5555}) &&
          (obs_3a_ctx1_vrf === {4{32'h2222_0000}}) &&
          (unmatched_rsp_cnt == 0) && !lsu_inv_err &&
          (lsu_outstanding[0] == 0) && (lsu_outstanding[1] == 0) &&
          (lsu_accepted[0] == lsu_terminal[0]) && (lsu_accepted[1] == lsu_terminal[1]);
      end
    end

    // =====================================================================
    // CASE 3b: Backpressure credit isolation + out-of-order completion (ctx1 before ctx0)
    // =====================================================================
    begin
      logic [3:0] r0, r1; logic [3:0] fg0, fg1; logic [15:0] cg0, cg1;
      logic [127:0] ld0, ld1;
      int g, c1_ret_before_c0_release;
      vrf_ret_cnt[0] = 0; vrf_ret_cnt[1] = 0;

      // Stall ctx0's LSU credit channel (uop_lsu_ctx_ready_lsu2rvv[0] = 0)!
      uop_lsu_ctx_ready_lsu2rvv = 2'b10; // ctx0 blocked, ctx1 ready!
      // Issue masked vle32 on ctx0 (blocks in u_lsu_rs[0]) then masked vle32 on ctx1!
      issue_one(0, 64'h2100, LOAD, enc_vle32_v(5'd6, 1'b0));
      issue_one(1, 64'h2101, LOAD, enc_vle32_v(5'd6, 1'b0));
      // Context 1 MUST bypass stalled Context 0 and issue to LSU immediately!
      g = 0;
      while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
      if (uop_lsu_valid_rvv2lsu[0] && (uop_lsu_owner_id_rvv2lsu[0] == 1'b1)) begin
        r1 = uop_lsu_rob_entry_rvv2lsu[0]; fg1 = uop_lsu_flush_gen_rvv2lsu[0]; cg1 = uop_lsu_ctx_gen_rvv2lsu[0];
        uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
        c031_vec_load(1, cg1, 32'h2000, ld1);
        send_lsu_rsp(1, r1, fg1, cg1, 1'b0, 5'd6, ld1);
        repeat (12) tick();
      end
      c1_ret_before_c0_release = vrf_ret_cnt[1];
      obs_3b_ctx1_first = (c1_ret_before_c0_release == 1) && (vrf_ret_cnt[0] == 0);

      // Now release ctx0 credit backpressure -> ctx0 issues and completes!
      uop_lsu_ctx_ready_lsu2rvv = 2'b11;
      g = 0;
      while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
      if (uop_lsu_valid_rvv2lsu[0] && (uop_lsu_owner_id_rvv2lsu[0] == 1'b0)) begin
        r0 = uop_lsu_rob_entry_rvv2lsu[0]; fg0 = uop_lsu_flush_gen_rvv2lsu[0]; cg0 = uop_lsu_ctx_gen_rvv2lsu[0];
        uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
        c031_vec_load(0, cg0, 32'h1000, ld0);
        send_lsu_rsp(0, r0, fg0, cg0, 1'b0, 5'd6, ld0);
      end
      wait_idle();

      // Now issue BOTH ctx0 and ctx1 masked loads so BOTH are simultaneously in-flight
      // at the SAME rob_entry, and return ctx1's completion FIRST (out-of-order across Contexts)!
      vrf_ret_cnt[0] = 0; vrf_ret_cnt[1] = 0;
      issue_one(0, 64'h2200, LOAD, enc_vle32_v(5'd7, 1'b0));
      issue_one(1, 64'h2201, LOAD, enc_vle32_v(5'd7, 1'b0));
      begin
        automatic int got0 = 0, got1 = 0;
        g = 0;
        while ((!(got0 && got1)) && g < 120) begin
          if (uop_lsu_valid_rvv2lsu[0]) begin
            if (uop_lsu_owner_id_rvv2lsu[0] == 1'b0 && !got0) begin
              r0 = uop_lsu_rob_entry_rvv2lsu[0]; fg0 = uop_lsu_flush_gen_rvv2lsu[0]; cg0 = uop_lsu_ctx_gen_rvv2lsu[0];
              got0 = 1;
            end else if (uop_lsu_owner_id_rvv2lsu[0] == 1'b1 && !got1) begin
              r1 = uop_lsu_rob_entry_rvv2lsu[0]; fg1 = uop_lsu_flush_gen_rvv2lsu[0]; cg1 = uop_lsu_ctx_gen_rvv2lsu[0];
              got1 = 1;
            end
            uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
          end else begin
            tick();
          end
          g++;
        end
        c031_vec_load(1, cg1, 32'h2000, ld1);
        c031_vec_load(0, cg0, 32'h1000, ld0);
        // Return Context 1 FIRST, then Context 0!
        send_lsu_rsp(1, r1, fg1, cg1, 1'b0, 5'd7, ld1);
        send_lsu_rsp(0, r0, fg0, cg0, 1'b0, 5'd7, ld0);
        wait_idle();
      end
      obs_3b_ctx0_vrf = last_vrf_ret[0];
      obs_3b_ctx1_vrf = last_vrf_ret[1];
      pass_3b_bp_ooo =
        obs_3b_ctx1_first &&
        (vrf_ret_cnt[0] == 1) && (vrf_ret_cnt[1] == 1) &&
        (obs_3b_ctx0_vrf === {32'h1111_0000, 32'hAAAA_5555, 32'h1111_0000, 32'hAAAA_5555}) &&
        (obs_3b_ctx1_vrf === {4{32'h2222_0000}}) &&
        (unmatched_rsp_cnt == 0) && !lsu_inv_err &&
        (lsu_inflight_cnt_o[0] == 0) && (lsu_inflight_cnt_o[1] == 0);
    end

    // =====================================================================
    // CASE 3c: Zvt vtle32 / vtse32 via REAL C031 + owner/txn/gen + foreign-owner reject
    // =====================================================================
`ifdef ZVT_ON
    begin
      logic [127:0] ld0, ld1, rd_back0, rd_back1;
      int g;
      automatic bit ok_c0 = 1'b0, ok_c1 = 1'b0, ok_foreign = 1'b0;
      logic [3:0] own0, own1;
      logic [15:0] gen0, gen1;

      // Configure FP32-MAC (mtwiden=1, SEW32, LMUL4) with vl=4 on BOTH Contexts
      issue_one(0, 64'h3000, RVV, enc_msetmtype(), (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      issue_one(0, 64'h3004, RVV, enc_msettn(5'd3), 32'd4);
      issue_one(1, 64'h3001, RVV, enc_msetmtype(), (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      issue_one(1, 64'h3005, RVV, enc_msettn(5'd3), 32'd4);
      wait_idle();

      // Context 0: vtle32 tile 0 row 0 from C031 @ 0x1000, then vtse32 tile 0 row 0 -> C031 @ 0x1100
      c031_vec_load(0, 16'd1, 32'h1000, ld0);
      issue_one(0, 64'h3100, LOAD, enc_vtle32(), 32'd0, mk_tss(4'd0, 1'b0, 4'd0));
      uop_lsu2vme_valid         = 1'b1;
      uop_lsu2vme_data          = ld0;
      uop_lsu2vme_owner_id      = 1'b0;
      uop_lsu2vme_rob_tag       = 64'h3100;
      uop_lsu2vme_ctx_gen       = 16'd1;
      uop_lsu2vme_txn_tag_valid = 1'b1;
      uop_lsu2vme_isolated      = 1'b0;
      g = 0; while (!uop_lsu2vme_ready && g < 50) begin tick(); g++; end
      tick();
      uop_lsu2vme_valid = 1'b0;
      wait_idle();

      issue_one(0, 64'h3104, STORE, enc_vtse32(), 32'd0, mk_tss(4'd0, 1'b0, 4'd0));
      g = 0; while (!uop_vme2lsu_valid && g < 100) begin tick(); g++; end
      if (uop_vme2lsu_valid) begin
        obs_3c_ctx0_vtse = uop_vme2lsu_data;
        own0 = {3'd0, uop_vme2lsu_owner_id};
        gen0 = uop_vme2lsu_ctx_gen;
        uop_vme2lsu_ready = 1'b1; tick(); uop_vme2lsu_ready = 1'b0;
        c031_vec_store(0, gen0, 32'h1100, obs_3c_ctx0_vtse, 16'hFFFF);
        c031_vec_load(0, gen0, 32'h1100, rd_back0);
        ok_c0 = (own0 == 4'd0) && (gen0 == 16'd1) && (rd_back0 === ld0) && (vme_owner_err_cnt == 0);
      end
      wait_idle();

      // Context 1: vtle32 tile 4 row 0 from C031 @ 0x2000 (owner_id=1), then vtse32 -> C031 @ 0x2100
      c031_vec_load(1, 16'd1, 32'h2000, ld1);
      issue_one(1, 64'h3101, LOAD, enc_vtle32(), 32'd0, mk_tss(4'd4, 1'b0, 4'd0));
      uop_lsu2vme_valid         = 1'b1;
      uop_lsu2vme_data          = ld1;
      uop_lsu2vme_owner_id      = 1'b1;
      uop_lsu2vme_rob_tag       = 64'h3101;
      uop_lsu2vme_ctx_gen       = 16'd1;
      uop_lsu2vme_txn_tag_valid = 1'b1;
      uop_lsu2vme_isolated      = 1'b0;
      g = 0; while (!uop_lsu2vme_ready && g < 50) begin tick(); g++; end
      tick();
      uop_lsu2vme_valid = 1'b0;
      wait_idle();

      issue_one(1, 64'h3105, STORE, enc_vtse32(), 32'd0, mk_tss(4'd4, 1'b0, 4'd0));
      g = 0; while (!uop_vme2lsu_valid && g < 100) begin tick(); g++; end
      if (uop_vme2lsu_valid) begin
        obs_3c_ctx1_vtse = uop_vme2lsu_data;
        own1 = {3'd0, uop_vme2lsu_owner_id};
        gen1 = uop_vme2lsu_ctx_gen;
        uop_vme2lsu_ready = 1'b1; tick(); uop_vme2lsu_ready = 1'b0;
        c031_vec_store(1, gen1, 32'h2100, obs_3c_ctx1_vtse, 16'hFFFF);
        c031_vec_load(1, gen1, 32'h2100, rd_back1);
        ok_c1 = (own1 == 4'd1) && (gen1 == 16'd1) && (rd_back1 === ld1) && (vme_owner_err_cnt == 0);
      end
      wait_idle();

      // Foreign-owner injection: ctx0 vtle32 receives response tagged owner_id=1 ->
      // MUST raise vme_lsu_owner_err_o and MUST NOT overwrite tile 0!
      begin
        automatic int err_before = vme_owner_err_cnt;
        automatic logic [127:0] after_foreign = '0;
        issue_one(0, 64'h3200, LOAD, enc_vtle32(), 32'd0, mk_tss(4'd0, 1'b0, 4'd0));
        uop_lsu2vme_valid         = 1'b1;
        uop_lsu2vme_data          = {4{32'hBAD0_BAD0}};
        uop_lsu2vme_owner_id      = 1'b1; // WRONG owner for ctx0!
        uop_lsu2vme_rob_tag       = 64'h3200;
        uop_lsu2vme_ctx_gen       = 16'd1;
        uop_lsu2vme_txn_tag_valid = 1'b1;
        uop_lsu2vme_isolated      = 1'b0;
        g = 0; while (!uop_lsu2vme_ready && g < 50) begin tick(); g++; end
        tick();
        uop_lsu2vme_valid = 1'b0;
        wait_idle();
        obs_3c_foreign_err = vme_owner_err_cnt - err_before;
        // Read back tile 0 via vtse32: MUST STILL hold ld0, NOT 0xBAD0_BAD0!
        issue_one(0, 64'h3204, STORE, enc_vtse32(), 32'd0, mk_tss(4'd0, 1'b0, 4'd0));
        g = 0; while (!uop_vme2lsu_valid && g < 100) begin tick(); g++; end
        if (uop_vme2lsu_valid) begin
          after_foreign = uop_vme2lsu_data;
          uop_vme2lsu_ready = 1'b1; tick(); uop_vme2lsu_ready = 1'b0;
        end
        wait_idle();
        ok_foreign = (obs_3c_foreign_err >= 1) && (after_foreign === ld0);
      end
      pass_3c_vme_lsu = ok_c0 && ok_c1 && ok_foreign;
    end
`else
    pass_3c_vme_lsu = 1'b1;
`endif

    cons_acc0 = lsu_accepted[0]; cons_term0 = lsu_terminal[0];
    cons_acc1 = lsu_accepted[1]; cons_term1 = lsu_terminal[1];
    cons_out0 = lsu_outstanding[0]; cons_out1 = lsu_outstanding[1];
    cons_inv  = lsu_inv_err;

    // =====================================================================
    // CASE 3d: ctx1 UNMASKED unit vle32.v (no rvv2lsu beat, born-issued
    // remap slot) completed by a NATIVE PARENT-KEY return. This is the
    // C043 oneTile deadlock path: identity comes only from the OwnerTag the
    // scalar LSU captured at uop intake.
    // =====================================================================
    begin
      automatic logic [127:0] pd = {4{32'hC1C1_0D0D}};
      automatic int g;
      hard_reset();
      issue_one(0, 64'h4400, RVV, enc_vsetivli_e32_m1_vl4());
      issue_one(1, 64'h4401, RVV, enc_vsetivli_e32_m1_vl4());
      wait_idle();
      issue_one(1, ptag(32'h41, 1), LOAD, enc_vle32_v(5'd8, 1'b1));
      g = 0;
      while ((lsu_inflight_cnt_o[1] == 0) && g < 100) begin tick(); g++; end
      send_lsu_rsp_parent(1, 32'h41, 16'd1, 5'd8, pd);
      wait_idle();
      obs_3d_ctx1_vrf = last_vrf_ret[1];
      pass_3d_ctx1_parent =
        (vrf_ret_cnt[1] == 1) && (obs_3d_ctx1_vrf === pd) &&
        (unmatched_rsp_cnt == 0) && (lsu_inflight_cnt_o[1] == 0);
    end

    // =====================================================================
    // CASE 3e: dual-Context parent-key loads, ctx1 completion FIRST
    // (out-of-order across Contexts on the native path).
    // =====================================================================
    begin
      automatic logic [127:0] pa = {4{32'hE0E0_0A0A}};
      automatic logic [127:0] pb = {4{32'hE1E1_0B0B}};
      automatic int g;
      hard_reset();
      issue_one(0, 64'h4500, RVV, enc_vsetivli_e32_m1_vl4());
      issue_one(1, 64'h4501, RVV, enc_vsetivli_e32_m1_vl4());
      wait_idle();
      issue_one(0, ptag(32'h51, 0), LOAD, enc_vle32_v(5'd9, 1'b1));
      issue_one(1, ptag(32'h52, 1), LOAD, enc_vle32_v(5'd9, 1'b1));
      g = 0;
      while (((lsu_inflight_cnt_o[0] == 0) || (lsu_inflight_cnt_o[1] == 0)) && g < 100) begin
        tick(); g++;
      end
      send_lsu_rsp_parent(1, 32'h52, 16'd1, 5'd9, pb);
      send_lsu_rsp_parent(0, 32'h51, 16'd1, 5'd9, pa);
      wait_idle();
      obs_3e_ctx0_vrf = last_vrf_ret[0];
      obs_3e_ctx1_vrf = last_vrf_ret[1];
      pass_3e_parent_ooo =
        (vrf_ret_cnt[0] == 1) && (vrf_ret_cnt[1] == 1) &&
        (obs_3e_ctx0_vrf === pa) && (obs_3e_ctx1_vrf === pb) &&
        (unmatched_rsp_cnt == 0) &&
        (lsu_inflight_cnt_o[0] == 0) && (lsu_inflight_cnt_o[1] == 0);
    end

    // =====================================================================
    // CASE 3f: foreign parent key (op_seq of a never-dispatched instruction)
    // and a nonzero subop_id completion MUST be rejected without touching
    // any live slot; the real completions then finish both Contexts.
    // =====================================================================
    begin
      automatic logic [127:0] c0 = {4{32'hF0F0_1010}};
      automatic logic [127:0] c1 = {4{32'hF1F1_1111}};
      automatic int g;
      automatic int unm_before;
      hard_reset();
      issue_one(0, 64'h4600, RVV, enc_vsetivli_e32_m1_vl4());
      issue_one(1, 64'h4601, RVV, enc_vsetivli_e32_m1_vl4());
      wait_idle();
      issue_one(0, ptag(32'h61, 0), LOAD, enc_vle32_v(5'd10, 1'b1));
      issue_one(1, ptag(32'h62, 1), LOAD, enc_vle32_v(5'd10, 1'b1));
      g = 0;
      while (((lsu_inflight_cnt_o[0] == 0) || (lsu_inflight_cnt_o[1] == 0)) && g < 100) begin
        tick(); g++;
      end
      unm_before = unmatched_rsp_cnt;
      send_lsu_rsp_parent(1, 32'h99, 16'd1, 5'd10, {4{32'hFAFA_9999}});
      send_lsu_rsp_parent(1, 32'h62, 16'd1, 5'd10, {4{32'hFAFA_8888}}, 8'd3);
      send_lsu_rsp_parent(1, 32'h62, 16'd1, 5'd10, c1);
      send_lsu_rsp_parent(0, 32'h61, 16'd1, 5'd10, c0);
      wait_idle();
      obs_3f_unmatched = unmatched_rsp_cnt - unm_before;
      pass_3f_parent_rej =
        (obs_3f_unmatched == 2) &&
        (vrf_ret_cnt[0] == 1) && (vrf_ret_cnt[1] == 1) &&
        (last_vrf_ret[0] === c0) && (last_vrf_ret[1] === c1) &&
        (lsu_inflight_cnt_o[0] == 0) && (lsu_inflight_cnt_o[1] == 0);
    end

`ifdef ZVT_ON
    // =====================================================================
    // CASE 3h: VME vtle32 via NATIVE PARENT-KEY lsu2vme return on ctx1
    // (identity checked against the load uop's own rob_tag slices), plus a
    // wrong-op_seq foreign return that must raise vme_lsu_owner_err_o and
    // leave the tile untouched.
    // =====================================================================
    begin
      automatic logic [127:0] good = {4{32'h5A5A_3C3C}};
      automatic logic [127:0] rb = '0;
      automatic int g;
      automatic int err_before;
      hard_reset();
      issue_one(0, 64'h4700, RVV, enc_msetmtype(), (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      issue_one(0, 64'h4704, RVV, enc_msettn(5'd3), 32'd4);
      issue_one(1, 64'h4701, RVV, enc_msetmtype(), (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      issue_one(1, 64'h4705, RVV, enc_msettn(5'd3), 32'd4);
      wait_idle();

      // Good parent-key tile load into ctx1 tile 5.
      issue_one(1, ptag(32'h71, 1), LOAD, enc_vtle32(), 32'd0, mk_tss(4'd5, 1'b0, 4'd0));
      uop_lsu2vme_valid           = 1'b1;
      uop_lsu2vme_data            = good;
      uop_lsu2vme_owner_id        = 1'b1;
      uop_lsu2vme_rob_tag         = ptag(32'h71, 1);
      uop_lsu2vme_ctx_gen         = 16'd1;
      uop_lsu2vme_txn_tag_valid   = 1'b0;
      uop_lsu2vme_isolated        = 1'b0;
      uop_lsu2vme_owner_op_seq    = 32'h71;
      uop_lsu2vme_subop_id        = '0;
      uop_lsu2vme_txn_parent_valid = 1'b1;
      g = 0; while (!uop_lsu2vme_ready && g < 50) begin tick(); g++; end
      tick();
      uop_lsu2vme_valid = 1'b0;
      uop_lsu2vme_txn_parent_valid = 1'b0;
      wait_idle();

      // Foreign parent key (op_seq never dispatched) into the SAME tile:
      // must be rejected with vme_lsu_owner_err_o and no tile corruption.
      err_before = vme_owner_err_cnt;
      issue_one(1, ptag(32'h72, 1), LOAD, enc_vtle32(), 32'd0, mk_tss(4'd5, 1'b0, 4'd0));
      uop_lsu2vme_valid           = 1'b1;
      uop_lsu2vme_data            = {4{32'hBAD2_BAD2}};
      uop_lsu2vme_owner_id        = 1'b1;
      uop_lsu2vme_rob_tag         = ptag(32'h72, 1);
      uop_lsu2vme_ctx_gen         = 16'd1;
      uop_lsu2vme_txn_tag_valid   = 1'b0;
      uop_lsu2vme_isolated        = 1'b0;
      uop_lsu2vme_owner_op_seq    = 32'h99;
      uop_lsu2vme_subop_id        = '0;
      uop_lsu2vme_txn_parent_valid = 1'b1;
      g = 0; while (!uop_lsu2vme_ready && g < 50) begin tick(); g++; end
      tick();
      uop_lsu2vme_valid = 1'b0;
      uop_lsu2vme_txn_parent_valid = 1'b0;
      wait_idle();
      obs_3h_foreign_err = vme_owner_err_cnt - err_before;

      issue_one(1, ptag(32'h73, 1), STORE, enc_vtse32(), 32'd0, mk_tss(4'd5, 1'b0, 4'd0));
      g = 0; while (!uop_vme2lsu_valid && g < 100) begin tick(); g++; end
      if (uop_vme2lsu_valid) begin
        rb = uop_vme2lsu_data;
        uop_vme2lsu_ready = 1'b1; tick(); uop_vme2lsu_ready = 1'b0;
      end
      wait_idle();
      pass_3h_vme_parent = (obs_3h_foreign_err >= 1) && (rb === good);
    end
`else
    pass_3h_vme_parent = 1'b1;
`endif

    // =====================================================================
    // CASE 3i: early native parent-key return arriving BEFORE the unmasked
    // vle32.v clears RvvCore CQ/LCQ/UQ behind a dependent FALU chain MUST
    // hold in u_lsu_res (never drop as unmatched) and retire both m2 beats.
    // =====================================================================
    begin
      automatic logic [127:0] pd0 = {4{32'h3F80_0001}};
      automatic logic [127:0] pd1 = {4{32'h4000_0002}};
      automatic int vret_before;
      hard_reset();
      issue_one(0, 64'h4900, RVV, enc_vsetivli_e32_m2_vl8());
      issue_one(0, 64'h4904, RVV, enc_vmv_v_x(5'd8), 32'h3F80_0000);
      wait_idle();
      vret_before = vrf_ret_cnt[0];
      for (int m = 0; m < 6; m++) begin
        issue_one(0, ptag(32'h88 + m, 0), RVV, enc_vfmul_vv(5'd8, 5'd8, 5'd8));
      end
      issue_one(0, ptag(32'h91, 0), LOAD, enc_vle32_v(5'd4, 1'b1));
      // vle32.v is still in CQ/LCQ/UQ behind the 6 dependent m2 vfmuls.
      obs_3i_early_inflight = int'(lsu_inflight_cnt_o[0]);
      send_lsu_rsp_parent(0, 32'h91, 16'd1, 5'd4, pd0);
      send_lsu_rsp_parent(0, 32'h91, 16'd1, 5'd5, pd1);
      wait_idle(400);
      obs_3i_vrf_hi = last_vrf_ret[0];
      obs_3i_unmatched = unmatched_rsp_cnt;
      pass_3i_predp_hold =
        (obs_3i_early_inflight == 0) &&
        (obs_3i_unmatched == 0) &&
        (lsu_inflight_cnt_o[0] == 0) &&
        ((vrf_ret_cnt[0] - vret_before) == 14) &&
        (obs_3i_vrf_hi === pd1);
    end

    // =====================================================================
    // CASE 3j: unmatched foreign parent-key response at u_lsu_res head while
    // Context 0 stays busy (6 vfmuls + pre-dispatch vle32.v + RAW-dependent
    // vfmul.vv waiting on the load) MUST pop immediately as unmatched without
    // blocking the valid early beats behind it (proves hold keys on exact
    // pending parent identity, never coarse Context occupancy).
    // =====================================================================
    begin
      automatic logic [127:0] pd0 = {4{32'h4000_0000}}; // 2.0
      automatic logic [127:0] pd1 = {4{32'h4040_0000}}; // 3.0
      automatic logic [127:0] exp_sq = {4{32'h4110_0000}}; // 3.0 * 3.0 = 9.0
      automatic int vret_before;
      automatic int unm_before;
      hard_reset();
      issue_one(0, 64'h4A00, RVV, enc_vsetivli_e32_m2_vl8());
      issue_one(0, 64'h4A04, RVV, enc_vmv_v_x(5'd8), 32'h3F80_0000);
      wait_idle();
      vret_before = vrf_ret_cnt[0];
      unm_before  = unmatched_rsp_cnt;
      for (int m = 0; m < 6; m++) begin
        issue_one(0, ptag(32'hA0 + m, 0), RVV, enc_vfmul_vv(5'd8, 5'd8, 5'd8));
      end
      issue_one(0, ptag(32'hA8, 0), LOAD, enc_vle32_v(5'd4, 1'b1));
      issue_one(0, ptag(32'hA9, 0), RVV, enc_vfmul_vv(5'd6, 5'd4, 5'd4));
      obs_3j_early_inflight = int'(lsu_inflight_cnt_o[0]);
      // Foreign parent key at u_lsu_res head, followed immediately by valid 0xA8 beats.
      send_lsu_rsp_parent(0, 32'hDE, 16'd1, 5'd4, {4{32'hDEAD_BEEF}});
      send_lsu_rsp_parent(0, 32'hA8, 16'd1, 5'd4, pd0);
      send_lsu_rsp_parent(0, 32'hA8, 16'd1, 5'd5, pd1);
      wait_idle(400);
      obs_3j_vrf_hi = last_vrf_ret[0];
      obs_3j_unmatched = unmatched_rsp_cnt - unm_before;
      pass_3j_predp_foreign =
        (obs_3j_early_inflight == 0) &&
        (obs_3j_unmatched == 1) &&
        (lsu_inflight_cnt_o[0] == 0) &&
        ((vrf_ret_cnt[0] - vret_before) == 16) &&
        (obs_3j_vrf_hi === exp_sq);
    end

    // =====================================================================
    // CASE 3g: stale ctx_generation parent-key return (Context reuse) is
    // dropped same-beat with lsu_stale_gen_drop_o and never writes the VRF.
    // Kept last: the old-generation ROB entry intentionally never completes.
    // =====================================================================
    begin
      automatic int g;
      hard_reset();
      issue_one(1, 64'h4801, RVV, enc_vsetivli_e32_m1_vl4());
      wait_idle();
      issue_one(1, ptag(32'h81, 1), LOAD, enc_vle32_v(5'd11, 1'b1));
      g = 0;
      while ((lsu_inflight_cnt_o[1] == 0) && g < 100) begin tick(); g++; end
      ctx_gen[1] = 16'd2;  // Context reuse: live generation advances
      tick();
      send_lsu_rsp_parent(1, 32'h81, 16'd1, 5'd11, {4{32'h5757_01D0}});
      repeat (8) tick();
      obs_3g_stale_drops = stale_gen_cnt;
      pass_3g_parent_stale = (obs_3g_stale_drops == 1) && (vrf_ret_cnt[1] == 0);
    end

    $display("LSU_OWNER_JSON_BEGIN");
    $display("{");
    $display("  \"schema\": \"cn_w3_c043_lsu_owner/v1\",");
    $display("  \"cases\": {");
    $display("    \"3a_rvv_masked\": {\"pass\": %s, \"ctx0_vrf\": \"0x%032x\", \"ctx1_vrf\": \"0x%032x\"},",
             pass_3a_rvv_masked ? "true" : "false", obs_3a_ctx0_vrf, obs_3a_ctx1_vrf);
    $display("    \"3b_bp_ooo\": {\"pass\": %s, \"ctx1_first\": %s, \"unmatched_rsp\": %0d},",
             pass_3b_bp_ooo ? "true" : "false", obs_3b_ctx1_first ? "true" : "false", unmatched_rsp_cnt);
    $display("    \"3c_vme_lsu\": {\"pass\": %s, \"foreign_owner_errs\": %0d, \"ctx0_vtse\": \"0x%032x\", \"ctx1_vtse\": \"0x%032x\"},",
             pass_3c_vme_lsu ? "true" : "false", obs_3c_foreign_err, obs_3c_ctx0_vtse, obs_3c_ctx1_vtse);
    $display("    \"3d_ctx1_parent\": {\"pass\": %s, \"ctx1_vrf\": \"0x%032x\"},",
             pass_3d_ctx1_parent ? "true" : "false", obs_3d_ctx1_vrf);
    $display("    \"3e_parent_ooo\": {\"pass\": %s, \"ctx0_vrf\": \"0x%032x\", \"ctx1_vrf\": \"0x%032x\"},",
             pass_3e_parent_ooo ? "true" : "false", obs_3e_ctx0_vrf, obs_3e_ctx1_vrf);
    $display("    \"3f_parent_reject\": {\"pass\": %s, \"foreign_unmatched\": %0d},",
             pass_3f_parent_rej ? "true" : "false", obs_3f_unmatched);
    $display("    \"3g_parent_stale\": {\"pass\": %s, \"stale_drops\": %0d},",
             pass_3g_parent_stale ? "true" : "false", obs_3g_stale_drops);
    $display("    \"3h_vme_parent\": {\"pass\": %s, \"foreign_errs\": %0d},",
             pass_3h_vme_parent ? "true" : "false", obs_3h_foreign_err);
    $display("    \"3i_parent_predp_hold\": {\"pass\": %s, \"early_inflight\": %0d, \"unmatched\": %0d, \"vrf_hi\": \"0x%032x\"},",
             pass_3i_predp_hold ? "true" : "false", obs_3i_early_inflight, obs_3i_unmatched, obs_3i_vrf_hi);
    $display("    \"3j_predp_foreign_head\": {\"pass\": %s, \"early_inflight\": %0d, \"foreign_unmatched\": %0d, \"vrf_hi\": \"0x%032x\"}",
             pass_3j_predp_foreign ? "true" : "false", obs_3j_early_inflight, obs_3j_unmatched, obs_3j_vrf_hi);
    $display("  },");
    $display("  \"c031_conservation\": {\"inv_err\": %s, \"out0\": %0d, \"out1\": %0d, \"acc0\": %0d, \"term0\": %0d, \"acc1\": %0d, \"term1\": %0d},",
             cons_inv ? "true" : "false", cons_out0, cons_out1,
             cons_acc0, cons_term0, cons_acc1, cons_term1);
    $display("  \"overall_pass\": %s",
             (pass_3a_rvv_masked && pass_3b_bp_ooo && pass_3c_vme_lsu &&
              pass_3d_ctx1_parent && pass_3e_parent_ooo && pass_3f_parent_rej &&
              pass_3g_parent_stale && pass_3h_vme_parent && pass_3i_predp_hold &&
              pass_3j_predp_foreign) ? "true" : "false");
    $display("}");
    $display("LSU_OWNER_JSON_END");

    if (pass_3a_rvv_masked && pass_3b_bp_ooo && pass_3c_vme_lsu &&
        pass_3d_ctx1_parent && pass_3e_parent_ooo && pass_3f_parent_rej &&
        pass_3g_parent_stale && pass_3h_vme_parent && pass_3i_predp_hold &&
        pass_3j_predp_foreign) begin
      $display("TB_RVV_LSU_OWNER: PASS");
      $finish(0);
    end else begin
      $display("TB_RVV_LSU_OWNER: FAIL");
      $fatal(1, "tb_rvv_lsu_owner failed");
    end
  end
endmodule
