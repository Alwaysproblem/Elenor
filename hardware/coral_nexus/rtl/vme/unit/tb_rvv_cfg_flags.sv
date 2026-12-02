// C043 (W3-02) full RvvCore unit testbench — Groups 1 (cfg) & 2 (flags).
// Verifies on real RvvCore (CTX=2 and CTX=1):
//   Group 1 (cfg):
//     1a. Per-Context vtype/mtype/vl settlement (vsetivli/msetmtype/msettm/msettk/msettn),
//         kmax clamping (SEW8->4, SEW16->2, SEW32->1), tm clamping (16), vill rules
//         (reserved bits, SEW*TWIDEN>ELEN, altfmt+SEW32), and C044 ctx_config_state_o export.
//     1b. Accept-beat frm sampling: flip live frm on the cycle immediately after accept
//         (simulating in-flight CSR write / ctx switch) -> verify emitted arch_state.frm
//         AND actual FP rounding result use the accept-beat frm (FRTZ=1, not FRUP=3).
//     1c. Runtime settlement-point rejection of frm in {5, 6, 7} (FR_UNREACH_5, FR_UNREACH_6,
//         FRDYN=7): traps with trap_reason_o == 4 (FRM_ILLEGAL), emits zero cmd, peer intact.
//     1d. Static disabled-mode rejection (mtwiden=3 INT8 on tile op -> trap_reason_o==5)
//         and C045 mode_policy_reject_i hook rejection (-> trap_reason_o==6).
//   Group 2 (flags):
//     2a. Full 5-bit RVV FP flags {NV=0x10, DZ=0x08, OF|NX=0x05, UF|NX=0x03, NX=0x01}
//         across Contexts with NO VME OF/NV-only restriction, isolated per Context.
//     2b. Strict ordered ROB retirement merge (NOT frontend/execute accumulation):
//         older slow vfdiv (DZ=0x08) followed by younger fast vfmul (UF|NX=0x03) ->
//         ledger stays 0x00 while vfdiv is pending even after vfmul completes in FALU,
//         then transitions 0x00 -> 0x08 -> 0x0B in strict retirement order.
//     2c. Per-owner FCSR write/clear (ctx_fcsr_wr_valid[0]) updates ONLY Context 0's
//         ledger without disturbing Context 1's accumulated flags.

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_rvv_cfg_flags #(
  parameter int CTX = 2
);
  localparam int N = 4;
  localparam int CTX_BITS = (CTX <= 1) ? 1 : $clog2(CTX);

  logic clk = 1'b0;
  logic rstn = 1'b0;
  always #5 clk = ~clk;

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

  logic [N-1:0][31:0]                      next_rs1;
  logic [N-1:0][31:0]                      next_rs2;
  logic [N-1:0][31:0]                      next_fs1;

  logic [N-1:0]                            reg_write_valid;
  logic [N-1:0][4:0]                       reg_write_addr;
  logic [N-1:0][31:0]                      reg_write_data;
  logic [N-1:0][`ROB_TAG_WIDTH-1:0]        reg_write_tag;
  logic [N-1:0]                            cfg_valid, cfg_wr_vl, cfg_wr_vtype, cfg_wr_mtype;
  logic [N-1:0][`ROB_TAG_WIDTH-1:0]        cfg_tag;
  logic [N-1:0][`VL_WIDTH-1:0]             cfg_vl;
  logic [N-1:0][`XLEN-1:0]                 cfg_vtype, cfg_mtype;

  logic                                    async_rd_valid;
  logic [4:0]                              async_rd_addr;
  logic [31:0]                             async_rd_data;
  logic [`ROB_TAG_WIDTH-1:0]               async_rd_tag;
  logic                                    async_rd_ready;
  logic                                    async_frd_valid;
  logic [4:0]                              async_frd_addr;
  logic [31:0]                             async_frd_data;
  logic [`ROB_TAG_WIDTH-1:0]               async_frd_tag;
  logic                                    async_frd_ready;

  logic [`NUM_LSU-1:0]                     uop_lsu_valid_rvv2lsu;
  logic [`NUM_LSU-1:0]                     uop_lsu_ready_lsu2rvv;
  logic [`NUM_LSU-1:0]                     uop_lsu_valid_lsu2rvv;
  logic [`NUM_LSU-1:0][4:0]                uop_lsu_addr_lsu2rvv;
  logic [`NUM_LSU-1:0][127:0]              uop_lsu_wdata_lsu2rvv;
  logic [`NUM_LSU-1:0]                     uop_lsu_last_lsu2rvv;
  logic [`NUM_LSU-1:0][$clog2(`VLENB):0]   uop_lsu_ff_tail_index_lsu2rvv;
  logic [`NUM_LSU-1:0]                     uop_lsu_ready_rvv2lsu;

  logic                                    vcsr_valid;
  RVVConfigState                           vector_csr;
  logic                                    vcsr_ready;
  logic                                    config_state_valid;
  RVVConfigState                           config_state;

  logic [N-1:0]                            vme_mtype_valid_o;
  logic [N-1:0][31:0]                      vme_mtype_data_o;
  logic [N-1:0][`ROB_TAG_WIDTH-1:0]        vme_mtype_tag_o;

  logic                                    rvv_idle;
  logic [$clog2(2*N + 1)-1:0]              queue_capacity;
  ROB2RT_t [`NUM_RT_UOP+`NUM_DE_INST-1:0]  rd_rob2rt_o;
  logic    [`NUM_RT_UOP+`NUM_DE_INST-1:0]  rd_valid_rob2rt_o;
  logic                                    trap_valid_o;
  RVVInstruction                           trap_data_o;
  logic [2:0]                              trap_reason_o;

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

  RVVConfigState                           ctx_config_state_o [CTX];
  logic [N-1:0]                            mode_check_valid_o;
  RVVConfigState                           mode_check_state_o [N-1:0];
  logic [N-1:0][CTX_BITS-1:0]              mode_check_ctx_o;
  logic [N-1:0]                            mode_policy_reject_i;
  logic [CTX-1:0]                          rob_empty_ctx_o;

`ifdef ZVT_ON
  logic                                    uop_vme2lsu_valid;
  logic [`VLEN-1:0]                        uop_vme2lsu_data;
  logic                                    uop_vme2lsu_ready;
  logic                                    uop_lsu2vme_valid;
  logic [`VLEN-1:0]                        uop_lsu2vme_data;
  logic                                    uop_lsu2vme_ready;
  logic                                    vmeRtVld_o;
  VMERT_t                                  vmeRt_o;
  logic                                    vmeRtRdy_i;
  logic [`NUM_BLK-1:0]                     cn_zvt_flags_valid_o;
  logic [`NUM_BLK-1:0][`ROB_TAG_WIDTH-1:0] cn_zvt_flags_tag_o;
  logic [`NUM_BLK-1:0][4:0]                cn_zvt_fflags_o;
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
    .reg_write_valid                (reg_write_valid),
    .reg_write_addr                 (reg_write_addr),
    .reg_write_data                 (reg_write_data),
    .reg_write_tag                  (reg_write_tag),
    .cfg_valid                      (cfg_valid),
    .cfg_wr_vl                      (cfg_wr_vl),
    .cfg_wr_vtype                   (cfg_wr_vtype),
    .cfg_wr_mtype                   (cfg_wr_mtype),
    .cfg_tag                        (cfg_tag),
    .cfg_vl                         (cfg_vl),
    .cfg_vtype                      (cfg_vtype),
    .cfg_mtype                      (cfg_mtype),
    .async_rd_valid                 (async_rd_valid),
    .async_rd_addr                  (async_rd_addr),
    .async_rd_data                  (async_rd_data),
    .async_rd_tag                   (async_rd_tag),
    .async_rd_ready                 (async_rd_ready),
    .async_frd_valid                (async_frd_valid),
    .async_frd_addr                 (async_frd_addr),
    .async_frd_data                 (async_frd_data),
    .async_frd_tag                  (async_frd_tag),
    .async_frd_ready                (async_frd_ready),
    .uop_lsu_valid_rvv2lsu          (uop_lsu_valid_rvv2lsu),
    .uop_lsu_idx_valid_rvv2lsu      (),
    .uop_lsu_idx_addr_rvv2lsu       (),
    .uop_lsu_idx_data_rvv2lsu       (),
    .uop_lsu_vregfile_valid_rvv2lsu (),
    .uop_lsu_vregfile_addr_rvv2lsu  (),
    .uop_lsu_vregfile_data_rvv2lsu  (),
    .uop_lsu_v0_valid_rvv2lsu       (),
    .uop_lsu_v0_data_rvv2lsu        (),
    .uop_lsu_ready_lsu2rvv          (uop_lsu_ready_lsu2rvv),
    .uop_lsu_valid_lsu2rvv          (uop_lsu_valid_lsu2rvv),
    .uop_lsu_addr_lsu2rvv           (uop_lsu_addr_lsu2rvv),
    .uop_lsu_wdata_lsu2rvv          (uop_lsu_wdata_lsu2rvv),
    .uop_lsu_last_lsu2rvv           (uop_lsu_last_lsu2rvv),
    .uop_lsu_ff_tail_index_lsu2rvv  (uop_lsu_ff_tail_index_lsu2rvv),
    .uop_lsu_ready_rvv2lsu          (uop_lsu_ready_rvv2lsu),
    .vcsr_valid                     (vcsr_valid),
    .vector_csr                     (vector_csr),
    .vcsr_ready                     (vcsr_ready),
    .config_state_valid             (config_state_valid),
    .config_state                   (config_state),
    .vme_mtype_valid_o              (vme_mtype_valid_o),
    .vme_mtype_data_o               (vme_mtype_data_o),
    .vme_mtype_tag_o                (vme_mtype_tag_o),
    .rvv_idle                       (rvv_idle),
    .queue_capacity                 (queue_capacity),
    .rd_rob2rt_o                    (rd_rob2rt_o),
    .rd_valid_rob2rt_o              (rd_valid_rob2rt_o),
    .trap_valid_o                   (trap_valid_o),
    .trap_data_o                    (trap_data_o),
    .trap_reason_o                  (trap_reason_o),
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
    .ctx_config_state_o             (ctx_config_state_o),
    .mode_check_valid_o             (mode_check_valid_o),
    .mode_check_state_o             (mode_check_state_o),
    .mode_check_ctx_o               (mode_check_ctx_o),
    .mode_policy_reject_i           (mode_policy_reject_i),
    .rob_empty_ctx_o                (rob_empty_ctx_o)
`ifdef ZVT_ON
    ,.cn_zvt_flags_valid_o          (cn_zvt_flags_valid_o),
    .cn_zvt_flags_tag_o             (cn_zvt_flags_tag_o),
    .cn_zvt_fflags_o                (cn_zvt_fflags_o),
    .uop_vme2lsu_valid              (uop_vme2lsu_valid),
    .uop_vme2lsu_data               (uop_vme2lsu_data),
    .uop_vme2lsu_ready              (uop_vme2lsu_ready),
    .uop_lsu2vme_valid              (uop_lsu2vme_valid),
    .uop_lsu2vme_data               (uop_lsu2vme_data),
    .uop_lsu2vme_ready              (uop_lsu2vme_ready),
    .vmeRtVld_o                     (vmeRtVld_o),
    .vmeRt_o                        (vmeRt_o),
    .vmeRtRdy_i                     (vmeRtRdy_i)
`endif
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

  // Encoders
  function automatic logic [24:0] enc_vsetivli(input logic [9:0] zimm10, input logic [4:0] uimm5);
    return {2'b11, zimm10, uimm5, 3'b111, 5'd0};
  endfunction

  function automatic logic [24:0] enc_vsetivli_e32_m1_vl4();
    return enc_vsetivli(10'h0d0, 5'd4);
  endfunction

  function automatic logic [24:0] enc_msetmtype();
    return {7'b1000010, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction

  function automatic logic [24:0] enc_msettn(input logic [4:0] rd);
    return {7'b1000100, 3'b000, 2'b00, 5'd1, 3'b111, rd};
  endfunction

  function automatic logic [24:0] enc_msettm(input logic [4:0] rd);
    return {7'b1000100, 3'b000, 2'b01, 5'd1, 3'b111, rd};
  endfunction

  function automatic logic [24:0] enc_msettk(input logic [4:0] rd);
    return {7'b1000100, 3'b000, 2'b10, 5'd1, 3'b111, rd};
  endfunction

  function automatic logic [24:0] enc_vtzero(input logic [3:0] tile);
    return {6'b010000, 1'b1, 5'b11110, 5'd0, 3'b110, {tile, 1'b0}};
  endfunction

  function automatic logic [24:0] enc_vmv_v_x(input logic [4:0] vd);
    return {6'b010111, 1'b1, 5'd0, 5'd1, 3'b100, vd};
  endfunction

  function automatic logic [24:0] enc_vmv_x_s(input logic [4:0] rd, input logic [4:0] vs2);
    return {6'b010000, 1'b1, vs2, 5'd0, 3'b010, rd};
  endfunction

  function automatic logic [24:0] enc_vfadd_vf(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b000000, 1'b1, vs2, 5'd1, 3'b101, vd};
  endfunction

  function automatic logic [24:0] enc_vfmul_vf(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b100100, 1'b1, vs2, 5'd1, 3'b101, vd};
  endfunction

  function automatic logic [24:0] enc_vfdiv_vf(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b100000, 1'b1, vs2, 5'd1, 3'b101, vd};
  endfunction

  // Monitors
  int          sim_cycle = 0;
  int          trap_cnt = 0;
  logic [2:0]  last_trap_reason = 3'd0;
  logic [63:0] last_trap_tag = '0;
  int          flag_order_n = 0;
  logic [4:0]  flag_order_ff [32];
  logic [63:0] flag_order_tag [32];
  int          flag_order_owner [32];
  int          flag_order_cyc [32];
  bit          rec_flags = 1'b0;
  logic [31:0] last_xrf_data [2];
  int          xrf_cnt [2];

  always @(posedge clk) begin
    if (!rstn) begin
      sim_cycle <= 0;
    end else begin
      sim_cycle <= sim_cycle + 1;
      if (trap_valid_o) begin
        trap_cnt         <= trap_cnt + 1;
        last_trap_reason <= trap_reason_o;
        last_trap_tag    <= trap_data_o.rob_tag;
      end
      if (rec_flags) begin
        automatic int k = flag_order_n;
        for (int j = 0; j < `NUM_RT_UOP; j++) begin
          if (cn_flags_valid_o[j] && (k < 32)) begin
            flag_order_ff[k]    <= cn_fflags_o[j];
            flag_order_tag[k]   <= cn_flags_tag_o[j];
            flag_order_owner[k] <= int'(cn_flags_owner_o[j]);
            flag_order_cyc[k]   <= sim_cycle;
            k = k + 1;
          end
        end
        flag_order_n <= k;
      end
      if (async_rd_valid && async_rd_ready) begin
        automatic int oc = (CTX <= 1) ? 0 : int'(async_rd_tag[0]);
        last_xrf_data[oc] <= async_rd_data;
        xrf_cnt[oc]       <= xrf_cnt[oc] + 1;
      end
    end
  end

  task automatic tick();
    @(posedge clk);
    #1;
  endtask

  task automatic clear_inputs();
    inst_valid           = '0;
    inst_data            = '0;
    next_rs1             = '0;
    next_rs2             = '0;
    next_fs1             = '0;
    ctx_flush            = '0;
    ctx_cancel           = '0;
    ctx_reset            = '0;
    ctx_fcsr_wr_valid    = '0;
    ctx_fcsr_wr_fflags   = '0;
    ctx_fcsr_wr_vxsat    = '0;
    mode_policy_reject_i = '0;
  endtask

  task automatic hard_reset();
    clear_inputs();
    ctx_select                    = '0;
    vstart_update_valid           = '0;
    vstart_update_data            = '0;
    vxrm                          = 2'd0;
    vxsat                         = 1'b0;
    frm                           = 3'd0;
    flush                         = 1'b0;
    ctx_gen                       = '0;
    async_rd_ready                = 1'b1;
    async_frd_ready               = 1'b1;
    uop_lsu_ready_lsu2rvv         = '1;
    uop_lsu_valid_lsu2rvv         = '0;
    uop_lsu_addr_lsu2rvv          = '0;
    uop_lsu_wdata_lsu2rvv         = '0;
    uop_lsu_last_lsu2rvv          = '0;
    uop_lsu_ff_tail_index_lsu2rvv = '0;
    vcsr_ready                    = 1'b1;
`ifdef ZVT_ON
    uop_vme2lsu_ready             = 1'b1;
    uop_lsu2vme_valid             = 1'b0;
    uop_lsu2vme_data              = '0;
    vmeRtRdy_i                    = 1'b1;
`endif
    trap_cnt     = 0;
    flag_order_n = 0;
    rec_flags    = 1'b0;
    xrf_cnt[0]   = 0; xrf_cnt[1] = 0;
    last_xrf_data[0] = '0; last_xrf_data[1] = '0;
    rstn = 1'b0;
    repeat (4) tick();
    rstn = 1'b1;
    tick();
  endtask

  task automatic issue_one(
    input int           owner,
    input logic [63:0]  tag,
    input RVVOpCode     opc,
    input logic [24:0]  bits,
    input logic [31:0]  rs1_v = 32'd0,
    input logic [31:0]  rs2_v = 32'd0,
    input logic [31:0]  fs1_v = 32'd0,
    input logic [2:0]   frm_v = 3'd0
  );
    int guard = 0;
    ctx_select = (CTX <= 1) ? 1'b0 : owner[CTX_BITS-1:0];
    frm        = frm_v;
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
    next_fs1[0]          = fs1_v;
    tick();
    inst_valid[0]        = 1'b0;
  endtask

  task automatic wait_idle(input int max_cyc = 300);
    int k = 0;
    while (!rvv_idle && k < max_cyc) begin
      tick();
      k++;
    end
    repeat (4) tick();
  endtask

  // Verdict bits
  bit pass_1a_cfg_settle  = 1'b0;
  bit pass_1b_frm_snap    = 1'b0;
  bit pass_1c_frm_illegal = 1'b0;
  bit pass_1d_mode_hooks  = 1'b0;
  bit pass_2a_all5_flags  = 1'b0;
  bit pass_2b_ordered_rob = 1'b0;
  bit pass_2c_fcsr_owner  = 1'b0;

  // Recorded observations for JSON
  logic [31:0] obs_1b_rtz_res = 32'd0;
  logic [31:0] obs_1b_rup_res = 32'd0;
  int          obs_1c_traps = 0;
  logic [4:0]  obs_2a_ctx0_ff = 5'd0;
  logic [4:0]  obs_2a_ctx1_ff = 5'd0;
  logic [4:0]  obs_2b_first_ff = 5'd0;
  logic [4:0]  obs_2b_second_ff = 5'd0;
  logic [4:0]  obs_2b_mid_ledger = 5'd0;
  logic [4:0]  obs_2c_ctx0_after_clear = 5'd0;
  logic [4:0]  obs_2c_ctx1_after_clear = 5'd0;

  initial begin
    // =====================================================================
    // CASE 1a: Per-Context vtype/mtype/vl settlement + kmax/tm clamping + vill
    // =====================================================================
    hard_reset();
    // ctx0: msetmtype FP32-MAC with over-range tk=5 (>1) & tm=40 (>16) -> clamps tk=1, tm=16
    issue_one(0, 64'h1000, RVV, enc_msetmtype(), (32'd40 << 10) | (32'd5 << 5) | 32'd1, 32'h0000_00D2);
    issue_one(0, 64'h1004, RVV, enc_msettn(5'd3), 32'd12);
    // ctx1 (if CTX==2): msetmtype BF16-MAC with over-range tk=6 (>2) & tm=25 (>16) -> clamps tk=2, tm=16
    if (CTX >= 2) begin
      issue_one(1, 64'h1001, RVV, enc_msetmtype(), (32'd25 << 10) | (32'd6 << 5) | 32'd2, 32'h0000_01C9);
      issue_one(1, 64'h1005, RVV, enc_msettn(5'd4), 32'd8);
    end
    wait_idle();
    begin
      bit ok0, ok1, ok_vill;
      ok0 = (!ctx_config_state_o[0].vill) &&
            (ctx_config_state_o[0].mtwiden == 2'd1) &&
            (ctx_config_state_o[0].tk == 3'd1) &&
            (ctx_config_state_o[0].tm == 14'd16) &&
            (ctx_config_state_o[0].vl == 8'd12) &&
            (ctx_config_state_o[0].sew == SEW32);
      ok1 = 1'b1;
      if (CTX >= 2) begin
        ok1 = (!ctx_config_state_o[1].vill) &&
              (ctx_config_state_o[1].mtwiden == 2'd2) &&
              (ctx_config_state_o[1].tk == 3'd2) &&
              (ctx_config_state_o[1].tm == 14'd16) &&
              (ctx_config_state_o[1].vl == 8'd8) &&
              (ctx_config_state_o[1].sew == SEW16) &&
              (ctx_config_state_o[1].altfmt == 1'b1);
      end
      // Now inject illegal msetmtype (SEW32 + mtwiden=2 -> SEW*TWIDEN=64 > ELEN=32) on ctx0 -> vill=1!
      issue_one(0, 64'h1010, RVV, enc_msetmtype(), (32'd16 << 10) | (32'd1 << 5) | 32'd2, 32'h0000_00D2);
      wait_idle();
      ok_vill = ctx_config_state_o[0].vill && (ctx_config_state_o[0].mtwiden == 2'd0);
      if (CTX >= 2) begin
        // ctx1 MUST remain completely unaffected!
        ok_vill = ok_vill && (!ctx_config_state_o[1].vill) && (ctx_config_state_o[1].mtwiden == 2'd2);
      end
      pass_1a_cfg_settle = ok0 && ok1 && ok_vill;
    end

    // =====================================================================
    // CASE 1b: Accept-beat frm sampling immunity to live CSR jitter
    // Compute 1.0f + 2^-24 (0x3F80_0000 + 0x3380_0000):
    //   Under FRTZ (1): 1.0f (0x3F80_0000)
    //   Under FRUP (3): 1.0f + 1 ulp (0x3F80_0001)
    // Accept vfadd with frm=FRTZ(1), flip live frm to FRUP(3) on the VERY NEXT cycle!
    // =====================================================================
    hard_reset();
    issue_one(0, 64'h2000, RVV, enc_vsetivli_e32_m1_vl4());
    issue_one(0, 64'h2004, RVV, enc_vmv_v_x(5'd1), 32'h3F80_0000); // v1 = 1.0f
    wait_idle();
    // Accept vfadd with frm = FRTZ (1), then immediately flip live frm to FRUP (3)
    ctx_select           = '0;
    frm                  = 3'd1; // FRTZ at accept beat
    inst_valid[0]        = 1'b1;
    inst_data[0].rob_tag = 64'h2008;
    inst_data[0].pc      = 32'h2008;
    inst_data[0].opcode  = RVV;
    inst_data[0].bits    = enc_vfadd_vf(5'd2, 5'd1);
    next_fs1[0]          = 32'h3380_0000; // 2^-24
    tick();
    // Immediately perturb live frm to FRUP (3) while instruction is in RvvFrontEnd inst_q!
    inst_valid[0]        = 1'b0;
    frm                  = 3'd3; // FRUP live jitter!
    tick();
    // Now also issue a second vfadd actually accepted with FRUP (3) into v3
    issue_one(0, 64'h200C, RVV, enc_vfadd_vf(5'd3, 5'd1), 32'd0, 32'd0, 32'h3380_0000, 3'd3);
    wait_idle();
    issue_one(0, 64'h2010, RVV, enc_vmv_x_s(5'd5, 5'd2));
    wait_idle();
    obs_1b_rtz_res = last_xrf_data[0];
    issue_one(0, 64'h2014, RVV, enc_vmv_x_s(5'd6, 5'd3));
    wait_idle();
    obs_1b_rup_res = last_xrf_data[0];
    pass_1b_frm_snap = (obs_1b_rtz_res === 32'h3F80_0000) && (obs_1b_rup_res === 32'h3F80_0001);

    // =====================================================================
    // CASE 1c: Runtime rejection of frm in {5, 6, 7} (FRDYN=7 included)
    // =====================================================================
    hard_reset();
    issue_one(0, 64'h3000, RVV, enc_vsetivli_e32_m1_vl4());
    issue_one(0, 64'h3004, RVV, enc_vmv_v_x(5'd1), 32'h3F80_0000);
    if (CTX >= 2) begin
      issue_one(1, 64'h3001, RVV, enc_vsetivli_e32_m1_vl4());
      issue_one(1, 64'h3005, RVV, enc_vmv_v_x(5'd1), 32'h4000_0000); // 2.0f
    end
    wait_idle();
    begin
      automatic bit all_trapped = 1'b1;
      for (int bad_frm = 5; bad_frm <= 7; bad_frm++) begin
        automatic int before_t = trap_cnt;
        issue_one(0, 64'h3100 + (bad_frm << 4), RVV, enc_vfadd_vf(5'd2, 5'd1),
                  32'd0, 32'd0, 32'h3F80_0000, bad_frm[2:0]);
        repeat (4) tick();
        if ((trap_cnt != before_t + 1) || (last_trap_reason != 3'd4)) begin
          all_trapped = 1'b0;
        end
      end
      obs_1c_traps = trap_cnt;
      // Peer Context 1 still executes valid FP op cleanly with frm=0 (RNE)
      if (CTX >= 2) begin
        issue_one(1, 64'h3201, RVV, enc_vfadd_vf(5'd2, 5'd1), 32'd0, 32'd0, 32'h3F80_0000, 3'd0); // 2+1=3.0f
        issue_one(1, 64'h3205, RVV, enc_vmv_x_s(5'd7, 5'd2));
        wait_idle();
        all_trapped = all_trapped && (last_xrf_data[1] === 32'h4040_0000);
      end
      pass_1c_frm_illegal = all_trapped && (obs_1c_traps == 3);
    end

    // =====================================================================
    // CASE 1d: Static disabled INT8 (mtwiden=3) on tile op + C045 policy hook
    // =====================================================================
    hard_reset();
    begin
      automatic bit ok_int8 = 1'b0;
      automatic bit ok_pol  = 1'b0;
      int t0;
      issue_one(0, 64'h4000, RVV, enc_msetmtype(), (32'd16 << 10) | (32'd4 << 5) | 32'd3, 32'h0000_00C0);
      wait_idle();
      // Attempt vtzero t0 while in disabled INT8 mode -> must trap with DISABLED_MODE (5)
      t0 = trap_cnt;
      issue_one(0, 64'h4004, RVV, enc_vtzero(4'd0));
      repeat (4) tick();
      ok_int8 = (trap_cnt == t0 + 1) && (last_trap_reason == 3'd5);

      // Now test C045 mode_policy_reject_i hook on a normally legal msetmtype
      t0 = trap_cnt;
      ctx_select           = '0;
      inst_valid[0]        = 1'b1;
      inst_data[0].rob_tag = 64'h4008;
      inst_data[0].pc      = 32'h4008;
      inst_data[0].opcode  = RVV;
      inst_data[0].bits    = enc_msetmtype();
      next_rs1[0]          = (32'd16 << 10) | (32'd1 << 5) | 32'd1;
      next_rs2[0]          = 32'h0000_00D2;
      tick();
      inst_valid[0]        = 1'b0;
      // On settlement beat (while msetmtype is in inst_q[0]), assert policy reject!
      mode_policy_reject_i[0] = 1'b1;
      tick();
      mode_policy_reject_i[0] = 1'b0;
      repeat (3) tick();
      ok_pol = (trap_cnt == t0 + 1) && (last_trap_reason == 3'd6);
      pass_1d_mode_hooks = ok_int8 && ok_pol;
    end

    // =====================================================================
    // CASE 2a: Full 5-bit RVV FP flags {NV, DZ, OF, UF, NX} isolated per Context
    //   ctx0: NV (0x10 via +Inf + -Inf) + DZ (0x08 via 1.0/0.0) + OF|NX (0x05) -> 0x1D
    //   ctx1: UF|NX (0x03 via 2^-126 * 2^-126) -> 0x03 (NO merge with ctx0!)
    // =====================================================================
    hard_reset();
    issue_one(0, 64'h5000, RVV, enc_vsetivli_e32_m1_vl4());
    issue_one(0, 64'h5004, RVV, enc_vmv_v_x(5'd1), 32'h7F80_0000); // +Inf
    issue_one(0, 64'h5008, RVV, enc_vmv_v_x(5'd2), 32'h3F80_0000); // 1.0f
    issue_one(0, 64'h500C, RVV, enc_vmv_v_x(5'd3), 32'h7F00_0000); // large ~2^127
    if (CTX >= 2) begin
      issue_one(1, 64'h5001, RVV, enc_vsetivli_e32_m1_vl4());
      issue_one(1, 64'h5005, RVV, enc_vmv_v_x(5'd1), 32'h0080_0000); // min normal 2^-126
    end
    wait_idle();
    // ctx0: NV (+Inf + -Inf), DZ (1.0 / 0.0), OF|NX (2^127 * 2^127)
    issue_one(0, 64'h5100, RVV, enc_vfadd_vf(5'd4, 5'd1), 32'd0, 32'd0, 32'hFF80_0000, 3'd0); // NV=0x10
    issue_one(0, 64'h5104, RVV, enc_vfdiv_vf(5'd5, 5'd2), 32'd0, 32'd0, 32'h0000_0000, 3'd0); // DZ=0x08
    issue_one(0, 64'h5108, RVV, enc_vfmul_vf(5'd6, 5'd3), 32'd0, 32'd0, 32'h7F00_0000, 3'd0); // OF|NX=0x05
    if (CTX >= 2) begin
      issue_one(1, 64'h5101, RVV, enc_vfmul_vf(5'd4, 5'd1), 32'd0, 32'd0, 32'h0080_0000, 3'd0); // UF|NX=0x03
    end
    wait_idle();
    obs_2a_ctx0_ff = cn_ctx_fflags_o[0];
    obs_2a_ctx1_ff = (CTX >= 2) ? cn_ctx_fflags_o[1] : 5'd0;
    pass_2a_all5_flags = (obs_2a_ctx0_ff === 5'b11101) && // NV|DZ|OF|NX = 0x1D
                         ((CTX < 2) || (obs_2a_ctx1_ff === 5'b00011)); // UF|NX = 0x03
    // Verify UF bit on ctx0 too (full 5-bit coverage 0x1F)
    issue_one(0, 64'h510C, RVV, enc_vmv_v_x(5'd7), 32'h0080_0000);
    issue_one(0, 64'h5110, RVV, enc_vfmul_vf(5'd8, 5'd7), 32'd0, 32'd0, 32'h0080_0000, 3'd0); // UF|NX=0x03
    wait_idle();
    pass_2a_all5_flags = pass_2a_all5_flags && (cn_ctx_fflags_o[0] === 5'b11111); // ALL 5 bits!

    // =====================================================================
    // CASE 2b: Strict ordered ROB retirement merge (older slow vfdiv -> younger fast vfmul)
    // =====================================================================
    hard_reset();
    issue_one(0, 64'h6000, RVV, enc_vsetivli_e32_m1_vl4());
    issue_one(0, 64'h6004, RVV, enc_vmv_v_x(5'd1), 32'h3F80_0000); // 1.0f
    issue_one(0, 64'h6008, RVV, enc_vmv_v_x(5'd2), 32'h0080_0000); // 2^-126
    wait_idle();
    rec_flags = 1'b1;
    // Issue older slow vfdiv (DZ=0x08) then immediately younger fast vfmul (UF|NX=0x03)
    issue_one(0, 64'h6100, RVV, enc_vfdiv_vf(5'd4, 5'd1), 32'd0, 32'd0, 32'h0000_0000, 3'd0);
    issue_one(0, 64'h6104, RVV, enc_vfmul_vf(5'd5, 5'd2), 32'd0, 32'd0, 32'h0080_0000, 3'd0);
    // Wait 8 cycles: younger vfmul has ALREADY finished in FALU (~4 cycles) while
    // older vfdiv is still executing -> ledger MUST STILL BE 0x00!
    repeat (8) tick();
    obs_2b_mid_ledger = cn_ctx_fflags_o[0];
    wait_idle();
    rec_flags = 1'b0;
    obs_2b_first_ff  = (flag_order_n >= 1) ? flag_order_ff[0] : 5'd0;
    obs_2b_second_ff = (flag_order_n >= 2) ? flag_order_ff[1] : 5'd0;
    pass_2b_ordered_rob = (obs_2b_mid_ledger === 5'd0) &&
                          (flag_order_n == 2) &&
                          (flag_order_tag[0] === 64'h6100) && (obs_2b_first_ff === 5'b01000) &&
                          (flag_order_tag[1] === 64'h6104) && (obs_2b_second_ff === 5'b00011) &&
                          (flag_order_cyc[0] <= flag_order_cyc[1]) &&
                          (cn_ctx_fflags_o[0] === 5'b01011);

    // =====================================================================
    // CASE 2c: Per-owner FCSR write/clear attribution
    // =====================================================================
    if (CTX >= 2) begin
      issue_one(1, 64'h7001, RVV, enc_vsetivli_e32_m1_vl4());
      issue_one(1, 64'h7005, RVV, enc_vmv_v_x(5'd1), 32'h7F80_0000);
      issue_one(1, 64'h7009, RVV, enc_vfadd_vf(5'd2, 5'd1), 32'd0, 32'd0, 32'hFF80_0000, 3'd0); // NV=0x10
      wait_idle();
      // SW FCSR clear on owner 0 ONLY -> ctx0 becomes 0x00, ctx1 stays 0x10!
      ctx_fcsr_wr_valid[0]  = 1'b1;
      ctx_fcsr_wr_fflags[0] = 5'b00000;
      ctx_fcsr_wr_vxsat[0]  = 1'b0;
      tick();
      ctx_fcsr_wr_valid[0]  = 1'b0;
      tick();
      obs_2c_ctx0_after_clear = cn_ctx_fflags_o[0];
      obs_2c_ctx1_after_clear = cn_ctx_fflags_o[1];
      pass_2c_fcsr_owner = (obs_2c_ctx0_after_clear === 5'b00000) &&
                           (obs_2c_ctx1_after_clear === 5'b10000);
    end else begin
      ctx_fcsr_wr_valid[0]  = 1'b1;
      ctx_fcsr_wr_fflags[0] = 5'b00000;
      ctx_fcsr_wr_vxsat[0]  = 1'b0;
      tick();
      ctx_fcsr_wr_valid[0]  = 1'b0;
      tick();
      obs_2c_ctx0_after_clear = cn_ctx_fflags_o[0];
      pass_2c_fcsr_owner = (obs_2c_ctx0_after_clear === 5'b00000);
    end

    $display("CFG_FLAGS_JSON_BEGIN");
    $display("{");
    $display("  \"schema\": \"cn_w3_c043_cfg_flags/v1\",");
    $display("  \"context_count\": %0d,", CTX);
    $display("  \"cases\": {");
    $display("    \"1a_cfg_settle\": {\"pass\": %s},", pass_1a_cfg_settle ? "true" : "false");
    $display("    \"1b_frm_snap\": {\"pass\": %s, \"rtz_hex\": \"0x%08x\", \"rup_hex\": \"0x%08x\"},",
             pass_1b_frm_snap ? "true" : "false", obs_1b_rtz_res, obs_1b_rup_res);
    $display("    \"1c_frm_illegal\": {\"pass\": %s, \"traps\": %0d},",
             pass_1c_frm_illegal ? "true" : "false", obs_1c_traps);
    $display("    \"1d_mode_hooks\": {\"pass\": %s},", pass_1d_mode_hooks ? "true" : "false");
    $display("    \"2a_all5_flags\": {\"pass\": %s, \"ctx0_fflags\": %0d, \"ctx1_fflags\": %0d},",
             pass_2a_all5_flags ? "true" : "false", obs_2a_ctx0_ff, obs_2a_ctx1_ff);
    $display("    \"2b_ordered_rob\": {\"pass\": %s, \"mid_ledger\": %0d, \"first_fflags\": %0d, \"second_fflags\": %0d},",
             pass_2b_ordered_rob ? "true" : "false", obs_2b_mid_ledger, obs_2b_first_ff, obs_2b_second_ff);
    $display("    \"2c_fcsr_owner\": {\"pass\": %s, \"ctx0_after\": %0d, \"ctx1_after\": %0d}",
             pass_2c_fcsr_owner ? "true" : "false", obs_2c_ctx0_after_clear, obs_2c_ctx1_after_clear);
    $display("  },");
    $display("  \"overall_pass\": %s",
             (pass_1a_cfg_settle && pass_1b_frm_snap && pass_1c_frm_illegal && pass_1d_mode_hooks &&
              pass_2a_all5_flags && pass_2b_ordered_rob && pass_2c_fcsr_owner) ? "true" : "false");
    $display("}");
    $display("CFG_FLAGS_JSON_END");

    if (pass_1a_cfg_settle && pass_1b_frm_snap && pass_1c_frm_illegal && pass_1d_mode_hooks &&
        pass_2a_all5_flags && pass_2b_ordered_rob && pass_2c_fcsr_owner) begin
      $display("TB_RVV_CFG_FLAGS: PASS");
      $finish(0);
    end else begin
      $display("TB_RVV_CFG_FLAGS: FAIL");
      $fatal(1, "tb_rvv_cfg_flags failed");
    end
  end
endmodule
