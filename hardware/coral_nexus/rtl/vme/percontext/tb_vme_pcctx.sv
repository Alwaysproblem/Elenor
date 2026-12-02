// C042 (W3-02) full RvvCore multi-Context per-Context isolation testbench.
// Runs all 5 directed cases (a)-(e) in one Verilator instance with interleaved
// dual-Context injection, checking exact write-event sequences and fflags bitmaps:
//   (a) Same rd (v2) dual-Context interleaved write: no cross-write, exact readback.
//   (b) Distinct FP exception flags across Contexts (ctx0=NV 0x10, ctx1=UF|NX 0x03):
//       flags never merge across Contexts.
//   (c) Context 0 ROB slice filled & stalled on LSU loads: Context 1 dispatches,
//       executes, and retires completely before Context 0 is released (no HoL).
//   (d) Single-Context cancel (ctx_cancel[0]) while both Contexts have in-flight ops:
//       Context 0 produces zero VRF/flag side effects; Context 1 completes intact.
//   (e) Directed flush (ctx_flush[0]) removes only Context 0 queued/ROB ops while
//       Context 1 survives in order, and Context 0 recovers cleanly post-flush.
// Also supports -GCTX=1 (cs1_c1 single-Context sanity mode).

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_vme_pcctx #(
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

  logic [N-1:0]                            inst_valid;
  RVVInstruction [N-1:0]                   inst_data;
  logic [N-1:0]                            inst_ready;

  logic [(2*N)-1:0]                        reg_read_valid;
  logic [(2*N)-1:0][31:0]                  reg_read_data;
  logic [N-1:0][31:0]                      freg_read_data;

  // 1-cycle pipelined scalar/FP operand feed matching RvvFrontEnd inst_q timing
  logic [N-1:0][31:0]                      next_rs1;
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
  logic [`NUM_LSU-1:0]                     uop_lsu_idx_valid_rvv2lsu;
  logic [`NUM_LSU-1:0][4:0]                uop_lsu_idx_addr_rvv2lsu;
  logic [`NUM_LSU-1:0][127:0]              uop_lsu_idx_data_rvv2lsu;
  logic [`NUM_LSU-1:0]                     uop_lsu_vregfile_valid_rvv2lsu;
  logic [`NUM_LSU-1:0][4:0]                uop_lsu_vregfile_addr_rvv2lsu;
  logic [`NUM_LSU-1:0][127:0]              uop_lsu_vregfile_data_rvv2lsu;
  logic [`NUM_LSU-1:0]                     uop_lsu_v0_valid_rvv2lsu;
  logic [`NUM_LSU-1:0][15:0]               uop_lsu_v0_data_rvv2lsu;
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

  logic [`NUM_RT_UOP-1:0]                  cn_flags_valid_o;
  logic [`NUM_RT_UOP-1:0][`ROB_TAG_WIDTH-1:0] cn_flags_tag_o;
  logic [`NUM_RT_UOP-1:0][4:0]             cn_fflags_o;
  logic [`NUM_RT_UOP-1:0][`VCSR_VXSAT_WIDTH-1:0] cn_vxsat_o;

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
    .uop_lsu_idx_valid_rvv2lsu      (uop_lsu_idx_valid_rvv2lsu),
    .uop_lsu_idx_addr_rvv2lsu       (uop_lsu_idx_addr_rvv2lsu),
    .uop_lsu_idx_data_rvv2lsu       (uop_lsu_idx_data_rvv2lsu),
    .uop_lsu_vregfile_valid_rvv2lsu (uop_lsu_vregfile_valid_rvv2lsu),
    .uop_lsu_vregfile_addr_rvv2lsu  (uop_lsu_vregfile_addr_rvv2lsu),
    .uop_lsu_vregfile_data_rvv2lsu  (uop_lsu_vregfile_data_rvv2lsu),
    .uop_lsu_v0_valid_rvv2lsu       (uop_lsu_v0_valid_rvv2lsu),
    .uop_lsu_v0_data_rvv2lsu        (uop_lsu_v0_data_rvv2lsu),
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
    .cn_flags_valid_o               (cn_flags_valid_o),
    .cn_flags_tag_o                 (cn_flags_tag_o),
    .cn_fflags_o                    (cn_fflags_o),
    .cn_vxsat_o                     (cn_vxsat_o)
`ifdef ZVT_ON
    ,.uop_vme2lsu_valid             (uop_vme2lsu_valid),
    .uop_vme2lsu_data               (uop_vme2lsu_data),
    .uop_vme2lsu_ready              (uop_vme2lsu_ready),
    .uop_lsu2vme_valid              (uop_lsu2vme_valid),
    .uop_lsu2vme_data               (uop_lsu2vme_data),
    .uop_lsu2vme_ready              (uop_lsu2vme_ready),
    .vmeRtVld_o                     (vmeRtVld_o),
    .vmeRt_o                        (vmeRt_o),
    .vmeRtRdy_i                     (vmeRtRdy_i),
    .cn_zvt_flags_valid_o           (cn_zvt_flags_valid_o),
    .cn_zvt_flags_tag_o             (cn_zvt_flags_tag_o),
    .cn_zvt_fflags_o                (cn_zvt_fflags_o)
`endif
  );

  // Align scalar/FP register reads with RvvFrontEnd's 1-cycle inst_q stage
  always_ff @(posedge clk or negedge rstn) begin
    if (!rstn) begin
      reg_read_valid <= '0;
      reg_read_data  <= '0;
      freg_read_data <= '0;
    end else begin
      for (int i = 0; i < N; i++) begin
        reg_read_valid[2*i]     <= inst_valid[i] & inst_ready[i];
        reg_read_valid[2*i + 1] <= inst_valid[i] & inst_ready[i];
        reg_read_data[2*i]      <= next_rs1[i];
        reg_read_data[2*i + 1]  <= '0;
        freg_read_data[i]       <= next_fs1[i];
      end
    end
  end

  // =========================================================================
  // Event monitors (reset per case)
  // =========================================================================
  localparam int MAX_EV = 128;

  typedef struct {
    int           cycle;
    logic [63:0]  tag;
    int           owner;
    logic [4:0]   vd;
    logic [31:0]  lane0;
  } vrf_wr_ev_t;

  typedef struct {
    int           cycle;
    logic [63:0]  tag;
    int           owner;
    logic [4:0]   fflags;
  } flag_ev_t;

  typedef struct {
    int           cycle;
    logic [63:0]  tag;
    int           owner;
    logic [31:0]  data;
  } xrf_rd_ev_t;

  int         sim_cycle = 0;
  bit         mon_enable = 1'b0;
  vrf_wr_ev_t vrf_evs [MAX_EV];
  int         vrf_ev_n = 0;
  flag_ev_t   flag_evs [MAX_EV];
  int         flag_ev_n = 0;
  xrf_rd_ev_t xrf_evs [MAX_EV];
  int         xrf_ev_n = 0;
  logic [4:0] ctx_fflags_acc [2];
  int         ctx_vrf_wr_cnt [2];

  always @(posedge clk) begin
    if (!rstn) begin
      sim_cycle <= 0;
    end else begin
      sim_cycle <= sim_cycle + 1;
      if (mon_enable) begin
        // Record VRF retirement write events (lanes 0..NUM_RT_UOP-1 are ROB retirements)
        for (int j = 0; j < `NUM_RT_UOP; j++) begin
          if (rd_valid_rob2rt_o[j] && rd_rob2rt_o[j].w_valid && (rd_rob2rt_o[j].w_type == VRF)) begin
            if (vrf_ev_n < MAX_EV) begin
              vrf_evs[vrf_ev_n].cycle = sim_cycle;
              vrf_evs[vrf_ev_n].tag   = rd_rob2rt_o[j].rob_tag;
              vrf_evs[vrf_ev_n].owner = int'(rd_rob2rt_o[j].owner_id);
              vrf_evs[vrf_ev_n].vd    = rd_rob2rt_o[j].w_index;
              vrf_evs[vrf_ev_n].lane0 = rd_rob2rt_o[j].w_data[31:0];
              vrf_ev_n++;
            end
            if (int'(rd_rob2rt_o[j].owner_id) < 2)
              ctx_vrf_wr_cnt[int'(rd_rob2rt_o[j].owner_id)]++;
          end
        end
        // Record native fflags deltas
        for (int j = 0; j < `NUM_RT_UOP; j++) begin
          if (cn_flags_valid_o[j]) begin
            if (flag_ev_n < MAX_EV) begin
              flag_evs[flag_ev_n].cycle  = sim_cycle;
              flag_evs[flag_ev_n].tag    = cn_flags_tag_o[j];
              flag_evs[flag_ev_n].owner  = int'(cn_flags_tag_o[j][0]);
              flag_evs[flag_ev_n].fflags = cn_fflags_o[j];
              flag_ev_n++;
            end
            ctx_fflags_acc[int'(cn_flags_tag_o[j][0])] |= cn_fflags_o[j];
          end
        end
        // Record scalar readback (vmv.x.s -> async_rd)
        if (async_rd_valid && async_rd_ready) begin
          if (xrf_ev_n < MAX_EV) begin
            xrf_evs[xrf_ev_n].cycle = sim_cycle;
            xrf_evs[xrf_ev_n].tag   = async_rd_tag;
            xrf_evs[xrf_ev_n].owner = int'(async_rd_tag[0]);
            xrf_evs[xrf_ev_n].data  = async_rd_data;
            xrf_ev_n++;
          end
        end
      end
    end
  end

  // =========================================================================
  // RVV 1.0 25-bit instruction builders (bits[31:7])
  // =========================================================================
  function automatic logic [24:0] enc_vsetivli_e32_m1_vl4();
    // vsetivli x0, 4, e32, m1, ta, ma
    return {2'b11, 10'h0d0, 5'd4, 3'b111, 5'd0};
  endfunction

  function automatic logic [24:0] enc_vmv_v_x(input logic [4:0] vd);
    return {6'b010111, 1'b1, 5'd0, 5'd1, 3'b100, vd};
  endfunction

  function automatic logic [24:0] enc_vadd_vx(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b000000, 1'b1, vs2, 5'd1, 3'b100, vd};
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

  function automatic logic [24:0] enc_vdivu_vx(input logic [4:0] vd, input logic [4:0] vs2);
    // vdivu.vx: OPMVX (3'b110), funct6 = 6'b100000
    return {6'b100000, 1'b1, vs2, 5'd1, 3'b110, vd};
  endfunction

  function automatic logic [24:0] enc_vle32_v(input logic [4:0] vd);
    // vle32.v vd, (x1): LOAD, nf=0, mew=0, mop=00, vm=1, lumop=0, rs1=1, width=110
    return {3'b000, 1'b0, 2'b00, 1'b1, 5'd0, 5'd1, 3'b110, vd};
  endfunction

  // =========================================================================
  // Helpers
  // =========================================================================
  task automatic tick();
    @(posedge clk);
    #1;
  endtask

  task automatic clear_monitors();
    vrf_ev_n          = 0;
    flag_ev_n         = 0;
    xrf_ev_n          = 0;
    ctx_fflags_acc[0] = 5'b0;
    ctx_fflags_acc[1] = 5'b0;
    ctx_vrf_wr_cnt[0] = 0;
    ctx_vrf_wr_cnt[1] = 0;
  endtask

  task automatic reset_dut();
    mon_enable                    = 1'b0;
    ctx_select                    = '0;
    ctx_reset                     = '0;
    vstart_update_valid           = '0;
    vstart_update_data            = '0;
    vxrm                          = 2'b00;
    vxsat                         = 1'b0;
    frm                           = 3'b000;
    flush                         = 1'b0;
    ctx_flush                     = '0;
    ctx_cancel                    = '0;
    inst_valid                    = '0;
    inst_data                     = '0;
    next_rs1                      = '0;
    next_fs1                      = '0;
    async_rd_ready                = 1'b1;
    async_frd_ready               = 1'b1;
    vcsr_ready                    = 1'b1;
    uop_lsu_ready_lsu2rvv         = '1;
    uop_lsu_valid_lsu2rvv         = '0;
    uop_lsu_addr_lsu2rvv          = '0;
    uop_lsu_wdata_lsu2rvv         = '0;
    uop_lsu_last_lsu2rvv          = '0;
    uop_lsu_ff_tail_index_lsu2rvv = '0;
`ifdef ZVT_ON
    uop_vme2lsu_ready             = 1'b1;
    uop_lsu2vme_valid             = 1'b0;
    uop_lsu2vme_data              = '0;
    vmeRtRdy_i                    = 1'b1;
`endif
    rstn = 1'b0;
    repeat (4) tick();
    rstn = 1'b1;
    repeat (2) tick();
    clear_monitors();
    mon_enable = 1'b1;
  endtask

  task automatic issue_one(
    input int           owner,
    input logic [63:0]  tag,
    input logic [31:0]  pc,
    input RVVOpCode     op,
    input logic [24:0]  bits,
    input logic [31:0]  rs1,
    input logic [31:0]  fs1,
    output bit          ok
  );
    int waited = 0;
    ok = 1'b0;
    ctx_select        = (CTX_BITS)'(owner);
    inst_valid        = 4'b0001;
    inst_data         = '0;
    inst_data[0].rob_tag = tag;
    inst_data[0].pc      = pc;
    inst_data[0].opcode  = op;
    inst_data[0].bits    = bits;
    next_rs1[0]       = rs1;
    next_fs1[0]       = fs1;
    #1;
    while (!inst_ready[0] && waited < 64) begin
      tick();
      waited++;
    end
    if (inst_ready[0]) begin
      ok = 1'b1;
      tick();
    end
    inst_valid = '0;
  endtask

  task automatic wait_idle(input int max_cyc, output bit reached);
    int c = 0;
    reached = 1'b0;
    while (c < max_cyc) begin
      if (rvv_idle) begin
        reached = 1'b1;
        return;
      end
      tick();
      c++;
    end
  endtask

  function automatic bit find_xrf(input logic [63:0] tag, output logic [31:0] val);
    val = 32'h0;
    for (int i = 0; i < xrf_ev_n; i++) begin
      if (xrf_evs[i].tag == tag) begin
        val = xrf_evs[i].data;
        return 1'b1;
      end
    end
    return 1'b0;
  endfunction

  function automatic bit find_vrf_wr(input logic [63:0] tag, input int owner, input logic [4:0] vd, input logic [31:0] lane0);
    for (int i = 0; i < vrf_ev_n; i++) begin
      if (vrf_evs[i].tag == tag && vrf_evs[i].owner == owner &&
          vrf_evs[i].vd == vd && vrf_evs[i].lane0 == lane0)
        return 1'b1;
    end
    return 1'b0;
  endfunction

  // =========================================================================
  // Report storage
  // =========================================================================
  bit pass_a = 1'b0, pass_b = 1'b0, pass_c = 1'b0, pass_d = 1'b0, pass_e = 1'b0, pass_f = 1'b0;
  string msg_a = "", msg_b = "", msg_c = "", msg_d = "", msg_e = "", msg_f = "";
  logic [4:0] b_ctx0_flags = 5'b0, b_ctx1_flags = 5'b0;
  logic [4:0] d_ctx0_flags = 5'b0, d_ctx1_flags = 5'b0;
  int a_wr_ctx0 = 0, a_wr_ctx1 = 0;
  int c_ctx1_retired_before_release = 0;
  bit e_saw_stale_div_wb = 1'b0;
  int e_ctx0_wr_before_lsu = 0;
  int f_rollover_flushes = (1 << `CN_FLUSH_GEN_WIDTH);
  bit f_ctx1_completed_while_blocked = 1'b0;
  int f_ctx0_wr_after_stale_lsu = 0;

  // =========================================================================
  // Case (a): Same rd (v2) dual-Context interleaved write — no cross-write
  // =========================================================================
  task automatic run_case_a();
    bit ok, idle_ok;
    logic [31:0] rd0, rd1;
    bit f0, f1;
    reset_dut();

    issue_one(0, 64'hA000, 32'h100, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);
    if (CTX > 1)
      issue_one(1, 64'hA001, 32'h200, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);

    // Interleaved writes to the SAME vector register v2!
    issue_one(0, 64'hA010, 32'h104, RVV, enc_vmv_v_x(5'd2),          32'h1111_0001, 32'd0, ok);
    if (CTX > 1)
      issue_one(1, 64'hA011, 32'h204, RVV, enc_vmv_v_x(5'd2),        32'h2222_000A, 32'd0, ok);
    issue_one(0, 64'hA020, 32'h108, RVV, enc_vadd_vx(5'd2, 5'd2),    32'h0000_0005, 32'd0, ok);
    if (CTX > 1)
      issue_one(1, 64'hA021, 32'h208, RVV, enc_vadd_vx(5'd2, 5'd2),  32'h0000_0003, 32'd0, ok);
    issue_one(0, 64'hA030, 32'h10C, RVV, enc_vmv_x_s(5'd1, 5'd2),    32'd0,         32'd0, ok);
    if (CTX > 1)
      issue_one(1, 64'hA031, 32'h20C, RVV, enc_vmv_x_s(5'd1, 5'd2),  32'd0,         32'd0, ok);

    wait_idle(200, idle_ok);
    a_wr_ctx0 = ctx_vrf_wr_cnt[0];
    a_wr_ctx1 = ctx_vrf_wr_cnt[1];
    f0 = find_xrf(64'hA030, rd0);
    f1 = find_xrf(64'hA031, rd1);

    if (!idle_ok) begin
      pass_a = 1'b0;
      msg_a  = "timeout waiting for rvv_idle";
    end else if (!f0 || rd0 !== 32'h1111_0006 ||
                 !find_vrf_wr(64'hA010, 0, 5'd2, 32'h1111_0001) ||
                 !find_vrf_wr(64'hA020, 0, 5'd2, 32'h1111_0006)) begin
      pass_a = 1'b0;
      msg_a  = $sformatf("ctx0 mismatch f0=%0b rd0=0x%08x wr0=%0d", f0, rd0, a_wr_ctx0);
    end else if (CTX > 1 && (!f1 || rd1 !== 32'h2222_000D ||
                 !find_vrf_wr(64'hA011, 1, 5'd2, 32'h2222_000A) ||
                 !find_vrf_wr(64'hA021, 1, 5'd2, 32'h2222_000D))) begin
      pass_a = 1'b0;
      msg_a  = $sformatf("ctx1 mismatch f1=%0b rd1=0x%08x wr1=%0d", f1, rd1, a_wr_ctx1);
    end else if (ctx_fflags_acc[0] !== 5'b0 || ctx_fflags_acc[1] !== 5'b0) begin
      pass_a = 1'b0;
      msg_a  = $sformatf("unexpected fflags ctx0=0x%02x ctx1=0x%02x", ctx_fflags_acc[0], ctx_fflags_acc[1]);
    end else begin
      pass_a = 1'b1;
      msg_a  = $sformatf("ctx0_v2=0x%08x ctx1_v2=0x%08x", rd0, (CTX > 1) ? rd1 : 32'h0);
    end
  endtask

  // =========================================================================
  // Case (b): FP flags do NOT merge across Contexts
  //   ctx0: vfadd.vf (+Inf + -Inf) -> NV only (5'b10000 = 0x10)
  //   ctx1: vfmul.vf (2^-126 * 2^-126) -> UF|NX only (5'b00011 = 0x03)
  // =========================================================================
  task automatic run_case_b();
    bit ok, idle_ok;
    bit saw0 = 1'b0, saw1 = 1'b0;
    reset_dut();

    issue_one(0, 64'hB000, 32'h300, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);
    if (CTX > 1)
      issue_one(1, 64'hB001, 32'h400, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);

    // Seed v1 with +Inf (ctx0) and 2^-126 (ctx1)
    issue_one(0, 64'hB010, 32'h304, RVV, enc_vmv_v_x(5'd1), 32'h7f80_0000, 32'd0, ok);
    if (CTX > 1)
      issue_one(1, 64'hB011, 32'h404, RVV, enc_vmv_v_x(5'd1), 32'h0080_0000, 32'd0, ok);

    // Back-to-back FP ops into shared FALU
    issue_one(0, 64'hB020, 32'h308, RVV, enc_vfadd_vf(5'd3, 5'd1), 32'd0, 32'hff80_0000, ok);
    if (CTX > 1)
      issue_one(1, 64'hB021, 32'h408, RVV, enc_vfmul_vf(5'd3, 5'd1), 32'd0, 32'h0080_0000, ok);

    wait_idle(200, idle_ok);
    b_ctx0_flags = ctx_fflags_acc[0];
    b_ctx1_flags = ctx_fflags_acc[1];

    for (int i = 0; i < flag_ev_n; i++) begin
      if (flag_evs[i].tag == 64'hB020 && flag_evs[i].fflags == 5'b10000) saw0 = 1'b1;
      if (flag_evs[i].tag == 64'hB021 && flag_evs[i].fflags == 5'b00011) saw1 = 1'b1;
    end

    if (!idle_ok) begin
      pass_b = 1'b0;
      msg_b  = "timeout waiting for rvv_idle";
    end else if (!saw0 || b_ctx0_flags !== 5'b10000) begin
      pass_b = 1'b0;
      msg_b  = $sformatf("ctx0 fflags expected 0x10 saw0=%0b acc=0x%02x", saw0, b_ctx0_flags);
    end else if (CTX > 1 && (!saw1 || b_ctx1_flags !== 5'b00011)) begin
      pass_b = 1'b0;
      msg_b  = $sformatf("ctx1 fflags expected 0x03 saw1=%0b acc=0x%02x", saw1, b_ctx1_flags);
    end else begin
      pass_b = 1'b1;
      msg_b  = $sformatf("ctx0_fflags=0x%02x ctx1_fflags=0x%02x", b_ctx0_flags, b_ctx1_flags);
    end
  endtask

  // =========================================================================
  // Case (c): Context 0 ROB slice full & waiting on LSU loads does NOT block
  //           Context 1 dispatch/execution/retirement (no HoL blocking).
  // =========================================================================
  task automatic run_case_c();
    bit ok, idle_ok;
    logic [31:0] rd1;
    bit f1;
    int waited;
    reset_dut();

    if (CTX <= 1) begin
      pass_c = 1'b1;
      msg_c  = "single-context mode (n/a)";
      return;
    end

    issue_one(0, 64'hC000, 32'h500, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);
    issue_one(1, 64'hC001, 32'h600, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);

    // Fill ALL ROB_DEPTH (=8) entries of ctx0 with unmasked unit-stride loads;
    // keep uop_lsu_valid_lsu2rvv = 0 so ctx0 ROB slice is 100% FULL & STALLED!
    for (int k = 0; k < `ROB_DEPTH; k++) begin
      issue_one(0, 64'hC100 + (k << 4), 32'h504 + (k * 4), LOAD, enc_vle32_v(5'(8 + k)), 32'h1000 + (k * 16), 32'd0, ok);
    end
    // Let ctx0 loads fill ROB[0]
    repeat (12) tick();

    // Now ctx0 has 0 retirements and a FULL ROB[0]. Issue 5 ctx1 ALU ops + readback!
    issue_one(1, 64'hC201, 32'h604, RVV, enc_vmv_v_x(5'd4),         32'h3333_0000, 32'd0, ok);
    issue_one(1, 64'hC211, 32'h608, RVV, enc_vadd_vx(5'd4, 5'd4),   32'h0000_0010, 32'd0, ok);
    issue_one(1, 64'hC221, 32'h60C, RVV, enc_vadd_vx(5'd4, 5'd4),   32'h0000_0020, 32'd0, ok);
    issue_one(1, 64'hC231, 32'h610, RVV, enc_vadd_vx(5'd4, 5'd4),   32'h0000_0005, 32'd0, ok);
    issue_one(1, 64'hC241, 32'h614, RVV, enc_vmv_x_s(5'd1, 5'd4),   32'd0,         32'd0, ok);

    // Wait up to 80 cycles for ctx1 to finish WHILE ctx0 is STILL stalled!
    waited = 0;
    f1     = 1'b0;
    while (!f1 && waited < 80) begin
      tick();
      f1 = find_xrf(64'hC241, rd1);
      waited++;
    end
    c_ctx1_retired_before_release = ctx_vrf_wr_cnt[1];

    if (!f1 || rd1 !== 32'h3333_0035 || ctx_vrf_wr_cnt[0] !== 0) begin
      pass_c = 1'b0;
      msg_c  = $sformatf("HoL fail: f1=%0b rd1=0x%08x ctx0_wr=%0d ctx1_wr=%0d",
                         f1, rd1, ctx_vrf_wr_cnt[0], c_ctx1_retired_before_release);
      return;
    end

    // Now release all 8 ctx0 LSU load responses and confirm clean completion!
    for (int k = 0; k < `ROB_DEPTH; k++) begin
      uop_lsu_valid_lsu2rvv[0]         = 1'b1;
      uop_lsu_addr_lsu2rvv[0]          = 5'(8 + k);
      uop_lsu_wdata_lsu2rvv[0]         = {4{32'hC000_0000 + k}};
      uop_lsu_last_lsu2rvv[0]          = 1'b0;
      uop_lsu_ff_tail_index_lsu2rvv[0] = 5'd16;
      #1;
      waited = 0;
      while (!uop_lsu_ready_rvv2lsu[0] && waited < 32) begin
        tick();
        waited++;
      end
      tick();
    end
    uop_lsu_valid_lsu2rvv = '0;

    wait_idle(120, idle_ok);
    if (!idle_ok || ctx_vrf_wr_cnt[0] !== `ROB_DEPTH) begin
      pass_c = 1'b0;
      msg_c  = $sformatf("ctx0 drain fail: idle=%0b ctx0_wr=%0d", idle_ok, ctx_vrf_wr_cnt[0]);
    end else begin
      pass_c = 1'b1;
      msg_c  = $sformatf("ctx1_retired_while_ctx0_stalled=%0d ctx1_v4=0x%08x ctx0_loads=%0d",
                         c_ctx1_retired_before_release, rd1, ctx_vrf_wr_cnt[0]);
    end
  endtask

  // =========================================================================
  // Case (d): Single-Context cancel (ctx_cancel[0]) does NOT clear peer queue
  //           or corrupt peer results, while cancelled ctx0 emits zero writes/flags.
  // =========================================================================
  task automatic run_case_d();
    bit ok, idle_ok;
    logic [31:0] rd0, rd1;
    bit f0, f1;
    reset_dut();

    if (CTX <= 1) begin
      pass_d = 1'b1;
      msg_d  = "single-context mode (n/a)";
      return;
    end

    // Step 1: Commit baseline values: ctx0 v5 = 0xAAAA_0001, v1 = +Inf;
    //                                 ctx1 v5 = 0xBBBB_0001, v1 = 2^-126.
    issue_one(0, 64'hD000, 32'h700, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);
    issue_one(1, 64'hD001, 32'h800, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);
    issue_one(0, 64'hD010, 32'h704, RVV, enc_vmv_v_x(5'd5), 32'hAAAA_0001, 32'd0, ok);
    issue_one(1, 64'hD011, 32'h804, RVV, enc_vmv_v_x(5'd5), 32'hBBBB_0001, 32'd0, ok);
    issue_one(0, 64'hD020, 32'h708, RVV, enc_vmv_v_x(5'd1), 32'h7f80_0000, 32'd0, ok);
    issue_one(1, 64'hD021, 32'h808, RVV, enc_vmv_v_x(5'd1), 32'h0080_0000, 32'd0, ok);
    wait_idle(120, idle_ok);
    clear_monitors();

    // Step 2: Interleave slow/FP/ALU bursts for BOTH contexts:
    //   ctx0 starts with slow vdivu.vx (keeps ROB[0] occupied while younger ops queue!),
    //   followed by vmv.v.x v5=0xDEAD_BEEF and vfadd.vf (+Inf+-Inf -> NV).
    //   ctx1 writes v5 = 0xBBBB_0001 + 0x98 = 0xBBBB_0099 and triggers UF|NX (0x03).
    issue_one(0, 64'hD100, 32'h710, RVV, enc_vdivu_vx(5'd9, 5'd5), 32'd3,         32'd0,         ok);
    issue_one(1, 64'hD101, 32'h810, RVV, enc_vadd_vx(5'd5, 5'd5),  32'h0000_0098, 32'd0,         ok);
    issue_one(0, 64'hD110, 32'h714, RVV, enc_vmv_v_x(5'd5),        32'hDEAD_BEEF, 32'd0,         ok);
    issue_one(1, 64'hD111, 32'h814, RVV, enc_vfmul_vf(5'd3, 5'd1), 32'd0,         32'h0080_0000, ok);
    issue_one(0, 64'hD120, 32'h718, RVV, enc_vfadd_vf(5'd3, 5'd1), 32'd0,         32'hff80_0000, ok);

    // Step 3: Pulse ctx_cancel[0] immediately while both contexts are in flight!
    ctx_cancel = 2'b01;
    tick();
    ctx_cancel = 2'b00;

    wait_idle(250, idle_ok);
    d_ctx0_flags = ctx_fflags_acc[0];
    d_ctx1_flags = ctx_fflags_acc[1];

    // Step 4: Read back v5 from BOTH contexts
    issue_one(0, 64'hD200, 32'h720, RVV, enc_vmv_x_s(5'd1, 5'd5), 32'd0, 32'd0, ok);
    issue_one(1, 64'hD201, 32'h820, RVV, enc_vmv_x_s(5'd1, 5'd5), 32'd0, 32'd0, ok);
    wait_idle(120, idle_ok);

    f0 = find_xrf(64'hD200, rd0);
    f1 = find_xrf(64'hD201, rd1);

    if (!idle_ok) begin
      pass_d = 1'b0;
      msg_d  = "timeout waiting for post-cancel drain";
    end else if (!f0 || rd0 !== 32'hAAAA_0001 || ctx_vrf_wr_cnt[0] !== 0 || d_ctx0_flags !== 5'b0) begin
      pass_d = 1'b0;
      msg_d  = $sformatf("ctx0 leaked after cancel: f0=%0b rd0=0x%08x wr0=%0d fflags0=0x%02x",
                         f0, rd0, ctx_vrf_wr_cnt[0], d_ctx0_flags);
    end else if (!f1 || rd1 !== 32'hBBBB_0099 || d_ctx1_flags !== 5'b00011) begin
      pass_d = 1'b0;
      msg_d  = $sformatf("ctx1 damaged by ctx0 cancel: f1=%0b rd1=0x%08x fflags1=0x%02x",
                         f1, rd1, d_ctx1_flags);
    end else begin
      pass_d = 1'b1;
      msg_d  = $sformatf("ctx0_v5=0x%08x(preserved) ctx1_v5=0x%08x ctx1_fflags=0x%02x",
                         rd0, rd1, d_ctx1_flags);
    end
  endtask

  // =========================================================================
  // Case (e): Directed flush (ctx_flush[0]) affects ONLY initiator Context 0;
  //           Context 1 survives multi_fifo_owner.clear_owner[0] in order,
  //           and Context 0 cleanly recovers for subsequent work.
  // =========================================================================
  task automatic run_case_e();
    bit ok, idle_ok;
    logic [31:0] rd0_pre, rd1, rd0_post;
    bit f0a, f1, f0b;
    reset_dut();

    if (CTX <= 1) begin
      pass_e = 1'b1;
      msg_e  = "single-context mode (n/a)";
      return;
    end

    // Commit baseline v6 values
    issue_one(0, 64'hE000, 32'h900, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);
    issue_one(1, 64'hE001, 32'hA00, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);
    issue_one(0, 64'hE010, 32'h904, RVV, enc_vmv_v_x(5'd6), 32'hCCCC_0001, 32'd0, ok);
    issue_one(1, 64'hE011, 32'hA04, RVV, enc_vmv_v_x(5'd6), 32'hDDDD_0001, 32'd0, ok);
    wait_idle(120, idle_ok);
    // Reset ctx0 ROB wptr to 0 while idle so pre-flush vdivu and post-flush
    // replacement vle32.v physically collide on the EXACT same ROB slot 0!
    ctx_flush = 2'b01;
    tick();
    ctx_flush = 2'b00;
    clear_monitors();

    // Step 1: Launch a slow accepted vdivu.vx on Context 0 (slot 0, computes 0xCCCC0001 / 5 = 0x28F5C28F).
    // Wait 6 cycles so it physically pops from u_div_rs and is actively running inside u_div (~28 cycles left).
    issue_one(0, 64'hE100, 32'h910, RVV, enc_vdivu_vx(5'd6, 5'd6), 32'd5, 32'd0, ok);
    repeat (6) tick();
    // Queue unaccepted ctx0 overwriting ALU op interleaved with ctx1's surviving ALU chain
    issue_one(1, 64'hE101, 32'hA10, RVV, enc_vadd_vx(5'd6, 5'd6), 32'h0000_0030, 32'd0, ok);
    issue_one(0, 64'hE110, 32'h914, RVV, enc_vmv_v_x(5'd6),       32'hBAD0_0000, 32'd0, ok);
    issue_one(1, 64'hE111, 32'hA14, RVV, enc_vadd_vx(5'd6, 5'd6), 32'h0000_0046, 32'd0, ok);

    // Step 2: Directed flush on Context 0 ONLY while the accepted vdivu.vx is STILL inside u_div!
    ctx_flush = 2'b01;
    tick();
    ctx_flush = 2'b00;

    // Step 3: IMMEDIATELY reallocate Context 0 ROB slot 0 with a replacement vle32.v v6,
    // holding external LSU response OFF so the replacement stays pending across the cycle
    // when the stale accepted vdivu.vx physically completes into the ROB writeback path!
    issue_one(0, 64'hE180, 32'h91C, LOAD, enc_vle32_v(5'd6), 32'h2000, 32'd0, ok);

    begin
      automatic bit saw_stale_div_wb = 1'b0;
      automatic int ctx0_wr_before_release = 0;
      automatic int waited = 0;
      for (int cyc = 0; cyc < 70; cyc++) begin
        if (dut.backend.res_valid_div[0] && (dut.backend.res_div[0].rob_entry == '0))
          saw_stale_div_wb = 1'b1;
        tick();
      end
      ctx0_wr_before_release = ctx_vrf_wr_cnt[0];
      e_saw_stale_div_wb   = saw_stale_div_wb;
      e_ctx0_wr_before_lsu = ctx0_wr_before_release;

      // Step 4: NOW release the replacement vle32.v's OWN LSU completion (0xCCCC_0042)
      uop_lsu_valid_lsu2rvv[0]         = 1'b1;
      uop_lsu_addr_lsu2rvv[0]          = 5'd6;
      uop_lsu_wdata_lsu2rvv[0]         = {4{32'hCCCC_0042}};
      uop_lsu_last_lsu2rvv[0]          = 1'b0;
      uop_lsu_ff_tail_index_lsu2rvv[0] = 5'd16;
      #1;
      while (!uop_lsu_ready_rvv2lsu[0] && waited < 32) begin
        tick();
        waited++;
      end
      tick();
      uop_lsu_valid_lsu2rvv = '0;

      wait_idle(120, idle_ok);

      // Step 5: Read back v6 for both contexts
      issue_one(0, 64'hE310, 32'h928, RVV, enc_vmv_x_s(5'd1, 5'd6), 32'd0, 32'd0, ok);
      issue_one(1, 64'hE201, 32'hA20, RVV, enc_vmv_x_s(5'd1, 5'd6), 32'd0, 32'd0, ok);
      wait_idle(120, idle_ok);

      f0b = find_xrf(64'hE310, rd0_post);
      f1  = find_xrf(64'hE201, rd1);
      f0a = find_vrf_wr(64'hE180, 0, 5'd6, 32'hCCCC_0042);
      rd0_pre = ctx0_wr_before_release;

      if (!idle_ok) begin
        pass_e = 1'b0;
        msg_e  = "timeout waiting for post-flush recovery";
      end else if (!saw_stale_div_wb) begin
        pass_e = 1'b0;
        msg_e  = "collision witness failed: old accepted vdivu never produced res_valid_div during hold window";
      end else if (ctx0_wr_before_release !== 0) begin
        pass_e = 1'b0;
        msg_e  = $sformatf("stale vdivu collided into reallocated slot 0! ctx0_wr_before_lsu=%0d rd0=0x%08x",
                           ctx0_wr_before_release, rd0_post);
      end else if (!f1 || rd1 !== 32'hDDDD_0077) begin
        pass_e = 1'b0;
        msg_e  = $sformatf("ctx1 corrupted by ctx0 flush: f1=%0b rd1=0x%08x", f1, rd1);
      end else if (!f0a || !f0b || rd0_post !== 32'hCCCC_0042) begin
        pass_e = 1'b0;
        msg_e  = $sformatf("replacement slot 0 completion mismatch: f0a=%0b f0b=%0b rd0_post=0x%08x",
                           f0a, f0b, rd0_post);
      end else begin
        pass_e = 1'b1;
        msg_e  = $sformatf("stale_div_wb=1 ctx0_pre_lsu_wr=%0d ctx1_v6=0x%08x ctx0_repl=0x%08x",
                           ctx0_wr_before_release, rd1, rd0_post);
      end
    end
  endtask
  // =========================================================================
  // Case (f): CTX-06 Forced Epoch Rollover Quiesce Guard on held u_lsu_map_info
  //           Hold a ctx0 load in u_lsu_map_info across (1 << CN_FLUSH_GEN_WIDTH)
  //           directed flushes so c_flush_gen wraps back to epoch 0.
  //           ctx0 MUST block reuse of epoch 0 (while peer ctx1 runs freely)
  //           until the stale load response (0xBAD0_9999) drains silently;
  //           only then may replacement load 64'hF200 allocate & retire 0x5555_0099.
  // =========================================================================
  task automatic run_case_f();
    localparam int ROLLOVER_N = (1 << `CN_FLUSH_GEN_WIDTH);
    bit ok, idle_ok;
    logic [31:0] rd0, rd1;
    bit f0a, f0b, f1;
    int waited;
    reset_dut();

    if (CTX <= 1) begin
      pass_f = 1'b1;
      msg_f  = "single-context mode (n/a)";
      return;
    end

    // Commit baseline v7 values
    issue_one(0, 64'hF000, 32'hB00, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);
    issue_one(1, 64'hF001, 32'hC00, RVV, enc_vsetivli_e32_m1_vl4(), 32'd0, 32'd0, ok);
    issue_one(0, 64'hF010, 32'hB04, RVV, enc_vmv_v_x(5'd7), 32'h5555_0001, 32'd0, ok);
    issue_one(1, 64'hF011, 32'hC04, RVV, enc_vmv_v_x(5'd7), 32'h6666_0001, 32'd0, ok);
    wait_idle(120, idle_ok);
    // Reset ctx0 ROB wptr to 0 while idle so held stale load 64'hF100 and
    // post-rollover replacement load 64'hF200 target the EXACT same ROB slot 0!
    ctx_flush = 2'b01;
    tick();
    ctx_flush = 2'b00;
    clear_monitors();

    // Step 1: Issue ctx0 unmasked unit-stride vle32.v v7 (held in u_lsu_map_info,
    //         uop_lsu_valid_lsu2rvv = 0 so response does NOT arrive yet).
    issue_one(0, 64'hF100, 32'hB10, LOAD, enc_vle32_v(5'd7), 32'h3000, 32'd0, ok);
    repeat (10) tick();

    // Step 2: Force exact epoch wrap-around with ROLLOVER_N (= 2^CN_FLUSH_GEN_WIDTH)
    //         directed flushes on ctx0 while stale load 64'hF100 stays in u_lsu_map_info.
    for (int f = 0; f < ROLLOVER_N; f++) begin
      ctx_flush = 2'b01;
      tick();
      ctx_flush = 2'b00;
    end

    // Step 3: Immediately issue ctx0 replacement load 64'hF200 (same slot 0 & vd=v7)
    //         plus peer ctx1 ALU + readback (must run freely with zero HoL!).
    issue_one(0, 64'hF200, 32'hB20, LOAD, enc_vle32_v(5'd7),       32'h3100,       32'd0, ok);
    issue_one(1, 64'hF201, 32'hC10, RVV,  enc_vadd_vx(5'd7, 5'd7), 32'h0000_0010,  32'd0, ok);
    issue_one(1, 64'hF211, 32'hC14, RVV,  enc_vmv_x_s(5'd1, 5'd7), 32'd0,          32'd0, ok);

    // Wait 35 cycles while STILL holding LSU responses OFF:
    //   - ctx1 MUST already have completed with 0x6666_0011 (zero HoL!)
    //   - ctx0 MUST remain quiesce-blocked (zero VRF writes)
    repeat (35) tick();
    f1 = find_xrf(64'hF211, rd1);
    f_ctx1_completed_while_blocked = f1 && (rd1 === 32'h6666_0011);

    // Step 4: Deliver LSU response #1 with POISON data (0xBAD0_9999) for stale load 64'hF100.
    //   - With quiesce guard: ROB[0] is still empty/blocked -> poison drops silently,
    //     epoch 0 quiesces -> replacement 64'hF200 dispatches and waits for response #2!
    //   - Without quiesce guard: 64'hF200 already reused slot 0 / epoch 0 -> poison
    //     immediately corrupts & retires 64'hF200 with 0xBAD0_9999!
    uop_lsu_valid_lsu2rvv[0]         = 1'b1;
    uop_lsu_addr_lsu2rvv[0]          = 5'd7;
    uop_lsu_wdata_lsu2rvv[0]         = {4{32'hBAD0_9999}};
    uop_lsu_last_lsu2rvv[0]          = 1'b0;
    uop_lsu_ff_tail_index_lsu2rvv[0] = 5'd16;
    #1;
    waited = 0;
    while (!uop_lsu_ready_rvv2lsu[0] && waited < 32) begin
      tick();
      waited++;
    end
    tick();
    uop_lsu_valid_lsu2rvv = '0;

    // Wait 15 cycles before delivering replacement's response #2
    repeat (15) tick();
    f_ctx0_wr_after_stale_lsu = ctx_vrf_wr_cnt[0];

    // Step 5: Deliver LSU response #2 with replacement 64'hF200's OWN data (0x5555_0099)
    uop_lsu_valid_lsu2rvv[0]         = 1'b1;
    uop_lsu_addr_lsu2rvv[0]          = 5'd7;
    uop_lsu_wdata_lsu2rvv[0]         = {4{32'h5555_0099}};
    uop_lsu_last_lsu2rvv[0]          = 1'b0;
    uop_lsu_ff_tail_index_lsu2rvv[0] = 5'd16;
    #1;
    waited = 0;
    while (!uop_lsu_ready_rvv2lsu[0] && waited < 32) begin
      tick();
      waited++;
    end
    tick();
    uop_lsu_valid_lsu2rvv = '0;

    wait_idle(120, idle_ok);
    issue_one(0, 64'hF220, 32'hB28, RVV, enc_vmv_x_s(5'd1, 5'd7), 32'd0, 32'd0, ok);
    wait_idle(120, idle_ok);

    f0a = find_vrf_wr(64'hF200, 0, 5'd7, 32'h5555_0099);
    f0b = find_xrf(64'hF220, rd0);

    if (!idle_ok) begin
      pass_f = 1'b0;
      msg_f  = "timeout waiting for post-rollover quiesce drain";
    end else if (!f_ctx1_completed_while_blocked) begin
      pass_f = 1'b0;
      msg_f  = $sformatf("peer ctx1 blocked during ctx0 epoch quiesce: f1=%0b rd1=0x%08x", f1, rd1);
    end else if (f_ctx0_wr_after_stale_lsu !== 0) begin
      pass_f = 1'b0;
      msg_f  = $sformatf("CTX-06 WRAP BUG: stale load hijacked rolled-over slot 0! wr_after_stale=%0d rd0=0x%08x",
                         f_ctx0_wr_after_stale_lsu, rd0);
    end else if (!f0a || !f0b || rd0 !== 32'h5555_0099 || ctx_vrf_wr_cnt[0] !== 1) begin
      pass_f = 1'b0;
      msg_f  = $sformatf("replacement load mismatch after quiesce: f0a=%0b f0b=%0b rd0=0x%08x wr0=%0d",
                         f0a, f0b, rd0, ctx_vrf_wr_cnt[0]);
    end else begin
      pass_f = 1'b1;
      msg_f  = $sformatf("width=%0d flushes=%0d ctx1_unblocked=1 wr_after_stale=0 ctx0_repl=0x%08x",
                         `CN_FLUSH_GEN_WIDTH, ROLLOVER_N, rd0);
    end
  endtask

  initial begin
    bit all_pass;
    string json_path;
    int fd;

    run_case_a();
    run_case_b();
    run_case_c();
    run_case_d();
    run_case_e();
    run_case_f();

    all_pass = pass_a && pass_b && pass_c && pass_d && pass_e && pass_f;

    $display("PCCTX_JSON_BEGIN");
    $display("{");
    $display("  \"schema\": \"cn_w3_pcctx_report/v1\",");
    $display("  \"context_count\": %0d,", CTX);
    $display("  \"flush_gen_width\": %0d,", `CN_FLUSH_GEN_WIDTH);
    $display("  \"all_pass\": %s,", all_pass ? "true" : "false");
    $display("  \"cases\": {");
    $display("    \"a_same_rd_dual_write\": {\"pass\": %s, \"detail\": \"%s\", \"wr_ctx0\": %0d, \"wr_ctx1\": %0d},",
             pass_a ? "true" : "false", msg_a, a_wr_ctx0, a_wr_ctx1);
    $display("    \"b_fflags_no_merge\": {\"pass\": %s, \"detail\": \"%s\", \"ctx0_fflags\": %0d, \"ctx1_fflags\": %0d},",
             pass_b ? "true" : "false", msg_b, b_ctx0_flags, b_ctx1_flags);
    $display("    \"c_rob_slice_no_hol\": {\"pass\": %s, \"detail\": \"%s\", \"ctx1_retired_before_release\": %0d},",
             pass_c ? "true" : "false", msg_c, c_ctx1_retired_before_release);
    $display("    \"d_single_ctx_cancel\": {\"pass\": %s, \"detail\": \"%s\", \"ctx0_fflags\": %0d, \"ctx1_fflags\": %0d},",
             pass_d ? "true" : "false", msg_d, d_ctx0_flags, d_ctx1_flags);
    $display("    \"e_directed_flush\": {\"pass\": %s, \"detail\": \"%s\", \"saw_stale_div_wb\": %s, \"ctx0_wr_before_lsu_release\": %0d},",
             pass_e ? "true" : "false", msg_e, e_saw_stale_div_wb ? "true" : "false", e_ctx0_wr_before_lsu);
    $display("    \"f_epoch_rollover_quiesce\": {\"pass\": %s, \"detail\": \"%s\", \"flush_gen_width\": %0d, \"rollover_flushes\": %0d, \"ctx1_completed_while_blocked\": %s, \"ctx0_wr_after_stale_lsu\": %0d}",
             pass_f ? "true" : "false", msg_f, `CN_FLUSH_GEN_WIDTH, f_rollover_flushes,
             f_ctx1_completed_while_blocked ? "true" : "false", f_ctx0_wr_after_stale_lsu);
    $display("  }");
    $display("}");
    $display("PCCTX_JSON_END");

    if ($value$plusargs("JSON_OUT=%s", json_path)) begin
      fd = $fopen(json_path, "w");
      if (fd != 0) begin
        $fwrite(fd, "{\n");
        $fwrite(fd, "  \"schema\": \"cn_w3_pcctx_report/v1\",\n");
        $fwrite(fd, "  \"context_count\": %0d,\n", CTX);
        $fwrite(fd, "  \"flush_gen_width\": %0d,\n", `CN_FLUSH_GEN_WIDTH);
        $fwrite(fd, "  \"all_pass\": %s,\n", all_pass ? "true" : "false");
        $fwrite(fd, "  \"cases\": {\n");
        $fwrite(fd, "    \"a_same_rd_dual_write\": {\"pass\": %s, \"detail\": \"%s\", \"wr_ctx0\": %0d, \"wr_ctx1\": %0d},\n",
                pass_a ? "true" : "false", msg_a, a_wr_ctx0, a_wr_ctx1);
        $fwrite(fd, "    \"b_fflags_no_merge\": {\"pass\": %s, \"detail\": \"%s\", \"ctx0_fflags\": %0d, \"ctx1_fflags\": %0d},\n",
                pass_b ? "true" : "false", msg_b, b_ctx0_flags, b_ctx1_flags);
        $fwrite(fd, "    \"c_rob_slice_no_hol\": {\"pass\": %s, \"detail\": \"%s\", \"ctx1_retired_before_release\": %0d},\n",
                pass_c ? "true" : "false", msg_c, c_ctx1_retired_before_release);
        $fwrite(fd, "    \"d_single_ctx_cancel\": {\"pass\": %s, \"detail\": \"%s\", \"ctx0_fflags\": %0d, \"ctx1_fflags\": %0d},\n",
                pass_d ? "true" : "false", msg_d, d_ctx0_flags, d_ctx1_flags);
        $fwrite(fd, "    \"e_directed_flush\": {\"pass\": %s, \"detail\": \"%s\", \"saw_stale_div_wb\": %s, \"ctx0_wr_before_lsu_release\": %0d},\n",
                pass_e ? "true" : "false", msg_e, e_saw_stale_div_wb ? "true" : "false", e_ctx0_wr_before_lsu);
        $fwrite(fd, "    \"f_epoch_rollover_quiesce\": {\"pass\": %s, \"detail\": \"%s\", \"flush_gen_width\": %0d, \"rollover_flushes\": %0d, \"ctx1_completed_while_blocked\": %s, \"ctx0_wr_after_stale_lsu\": %0d}\n",
                pass_f ? "true" : "false", msg_f, `CN_FLUSH_GEN_WIDTH, f_rollover_flushes,
                f_ctx1_completed_while_blocked ? "true" : "false", f_ctx0_wr_after_stale_lsu);
        $fwrite(fd, "  }\n");
        $fwrite(fd, "}\n");
        $fclose(fd);
      end
    end

    if (all_pass) begin
      $display("TB_VME_PCCTX: PASS");
      $finish(0);
    end else begin
      $display("TB_VME_PCCTX: FAIL");
      $finish(1);
    end
  end
endmodule
