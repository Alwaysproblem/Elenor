// rvv_service_probe_inc.svh — T011 Phase A passive RVV FALU service probe taps.
//
// Included once inside coral_tile_scalar_top under `!SYNTHESIS && VERILATOR`.
// Read-only observational wires ONLY: every declaration is a `wire` driven by
// a continuous assignment over pre-existing nets/hierarchical references; no
// probe wire feeds functional logic, no clock, no state.
//
// Under scalar-only builds (without ZVE32F_ON), the RVV backend does not exist
// and `cnpr_rvv_present` is tied to 1'b0 so the C++ probe skips opening
// rvv_service.jsonl while every public_flat tap symbol stays compile-checked.

`ifdef ZVE32F_ON
`include "rvv_backend_define.svh"
`define CN_RVV_BE u_core.u_core.rvvCore.rvvCoreWrapper.core.backend

wire        cnpr_rvv_present /*verilator public_flat*/ = 1'b1;
wire [31:0] cnpr_rvv_dp_lanes /*verilator public_flat*/ = 32'(`NUM_DP_UOP);
wire [31:0] cnpr_rvv_rs_lanes /*verilator public_flat*/ = 32'(`NUM_FALU);
wire [31:0] cnpr_rvv_vlenb /*verilator public_flat*/ = 32'(`VLENB);

// Dispatch-side offer (o) and accept gates (g):
//   o[i]:    u_dispatch.u_ctrl.uop_valid[i] (post-RAW/vr_limit hazard,
//            pre-ROB/RS-ready) AND uop_exe_unit in FALU class.
//   g[3i+0]: ROB ready for lane i (uop_ready_rob2dp[i])
//   g[3i+1]: FALU RS ready for lane i (rs_ready_falu2dp[i])
//   g[3i+2]: FALU RS push fire for lane i (rs_valid_dp2falu[i] && rs_ready_falu2dp[i])
wire [`NUM_DP_UOP-1:0]   cnpr_rvv_falu_offer /*verilator public_flat*/;
wire [`NUM_DP_UOP*3-1:0] cnpr_rvv_falu_gates /*verilator public_flat*/;

for (genvar rvv_i = 0; rvv_i < `NUM_DP_UOP; rvv_i++) begin : g_rvv_svc_dp
  wire [4:0] rvv_eu = 5'(`CN_RVV_BE.u_dispatch.u_ctrl.uop_ctrl[rvv_i].uop_exe_unit);
  wire rvv_is_falu = (rvv_eu == 5'(VEU_FNCMP)) || (rvv_eu == 5'(VEU_FCMP)) ||
                     (rvv_eu == 5'(VEU_FMA))   || (rvv_eu == 5'(VEU_FCVT)) ||
                     (rvv_eu == 5'(VEU_FTBL));
  assign cnpr_rvv_falu_offer[rvv_i] =
      `CN_RVV_BE.u_dispatch.u_ctrl.uop_valid[rvv_i] && rvv_is_falu;
  assign cnpr_rvv_falu_gates[rvv_i*3 + 0] = `CN_RVV_BE.uop_ready_rob2dp[rvv_i];
  assign cnpr_rvv_falu_gates[rvv_i*3 + 1] = `CN_RVV_BE.rs_ready_falu2dp[rvv_i];
  assign cnpr_rvv_falu_gates[rvv_i*3 + 2] =
      `CN_RVV_BE.rs_valid_dp2falu[rvv_i] && `CN_RVV_BE.rs_ready_falu2dp[rvv_i];
end

// FALU RS output & issue stage:
//   e:    |fifo_almost_empty_rs2falu (RS holds at most one entry)
//   v:    uop_valid_rs2falu (RS output lane valid mask)
//   t[k]: u_falu.uop_type[k], 4 bits {tbl, cvt, cmp, addmul}
//   r[k]: u_falu.falu_uop_rdy[k], 4 bits {tbl, cvt, cmp, addmul}
//   p:    pop_falu2rs (RS output lane pop mask)
//   q:    u_falu.falu_uop_vld (FALU unit-indexed accept/issue valid mask)
wire                     cnpr_rvv_falu_ae /*verilator public_flat*/ =
    |`CN_RVV_BE.fifo_almost_empty_rs2falu;
wire [`NUM_FALU-1:0]     cnpr_rvv_falu_rs_vld /*verilator public_flat*/ =
    `CN_RVV_BE.uop_valid_rs2falu;
wire [`NUM_FALU*4-1:0]   cnpr_rvv_falu_uop_type /*verilator public_flat*/;
wire [`NUM_FALU*4-1:0]   cnpr_rvv_falu_uop_rdy /*verilator public_flat*/;
wire [`NUM_FALU-1:0]     cnpr_rvv_falu_pop /*verilator public_flat*/ =
    `CN_RVV_BE.pop_falu2rs;
wire [`NUM_FALU-1:0]     cnpr_rvv_falu_unit_vld /*verilator public_flat*/ =
    `CN_RVV_BE.u_falu.falu_uop_vld;

// FALU unit results & arbiter grant:
//   u[2k+0]: res_valid_falu[k]
//   u[2k+1]: res_ready_falu[k]
//   a[k]:    grant_arb[NUM_PU - NUM_FALU + k] (arbiter pop of unit k result FIFO)
wire [`NUM_FALU*2-1:0]   cnpr_rvv_falu_res_hs /*verilator public_flat*/;
wire [`NUM_FALU-1:0]     cnpr_rvv_falu_arb_grant /*verilator public_flat*/ =
    `CN_RVV_BE.grant_arb[`NUM_PU-1:`NUM_PU-`NUM_FALU];

// Per-unit passive FALU uop identity taps (cn_probe_rvv_falu_uop/v1):
// read-only continuous assignments over u_rob and u_falu; zero functional impact.
wire [CONTEXT_COUNT-1:0][`ROB_DEPTH-1:0][`ROB_TAG_WIDTH-1:0] cnpr_rvv_rob_tag;
wire [CONTEXT_COUNT-1:0][`ROB_DEPTH-1:0][15:0]               cnpr_rvv_rob_act;
wire [CONTEXT_COUNT-1:0][`ROB_DEPTH-1:0][2:0]                cnpr_rvv_rob_sew;
wire [CONTEXT_COUNT-1:0][`ROB_DEPTH-1:0]                     cnpr_rvv_rob_last;

for (genvar rvv_c = 0; rvv_c < CONTEXT_COUNT; rvv_c++) begin : g_rvv_rob_tbl
  for (genvar rvv_r = 0; rvv_r < `ROB_DEPTH; rvv_r++) begin : g_entry
    assign cnpr_rvv_rob_tag[rvv_c][rvv_r] =
        `CN_RVV_BE.u_rob.gen_rob_ctx[rvv_c].u_uop_info_fifo.mem[rvv_r].rob_tag;
    assign cnpr_rvv_rob_sew[rvv_c][rvv_r] =
        `CN_RVV_BE.u_rob.gen_rob_ctx[rvv_c].u_uop_info_fifo.mem[rvv_r].vector_csr.sew;
    assign cnpr_rvv_rob_last[rvv_c][rvv_r] =
        `CN_RVV_BE.u_rob.gen_rob_ctx[rvv_c].u_uop_info_fifo.mem[rvv_r].last_uop_valid;
    for (genvar rvv_b = 0; rvv_b < 16; rvv_b++) begin : g_byte
      assign cnpr_rvv_rob_act[rvv_c][rvv_r][rvv_b] =
          (rvv_b < `VLENB)
              ? (`CN_RVV_BE.u_rob.gen_rob_ctx[rvv_c].u_uop_info_fifo.mem[rvv_r].byte_type[rvv_b] == 2'b11)
              : 1'b0;
    end
  end
end

wire [`NUM_FALU*8-1:0]  cnpr_rvv_falu_iss_ctx /*verilator public_flat*/;
wire [`NUM_FALU*16-1:0] cnpr_rvv_falu_iss_gen /*verilator public_flat*/;
wire [`NUM_FALU*32-1:0] cnpr_rvv_falu_iss_seq /*verilator public_flat*/;
wire [`NUM_FALU*8-1:0]  cnpr_rvv_falu_iss_rob /*verilator public_flat*/;
wire [`NUM_FALU*8-1:0]  cnpr_rvv_falu_iss_uidx /*verilator public_flat*/;
wire [`NUM_FALU*4-1:0]  cnpr_rvv_falu_iss_type /*verilator public_flat*/;
wire [`NUM_FALU-1:0]    cnpr_rvv_falu_iss_last /*verilator public_flat*/;
wire [`NUM_FALU*16-1:0] cnpr_rvv_falu_iss_actmask /*verilator public_flat*/;
wire [`NUM_FALU*4-1:0]  cnpr_rvv_falu_iss_sew /*verilator public_flat*/;

wire [`NUM_FALU*8-1:0]  cnpr_rvv_falu_ret_ctx /*verilator public_flat*/;
wire [`NUM_FALU*16-1:0] cnpr_rvv_falu_ret_gen /*verilator public_flat*/;
wire [`NUM_FALU*32-1:0] cnpr_rvv_falu_ret_seq /*verilator public_flat*/;
wire [`NUM_FALU*8-1:0]  cnpr_rvv_falu_ret_rob /*verilator public_flat*/;
wire [`NUM_FALU-1:0]    cnpr_rvv_falu_ret_last /*verilator public_flat*/;
wire [`NUM_FALU*16-1:0] cnpr_rvv_falu_ret_actmask /*verilator public_flat*/;
wire [`NUM_FALU*4-1:0]  cnpr_rvv_falu_ret_sew /*verilator public_flat*/;

for (genvar rvv_k = 0; rvv_k < `NUM_FALU; rvv_k++) begin : g_rvv_svc_unit
  assign cnpr_rvv_falu_uop_type[rvv_k*4 +: 4] = `CN_RVV_BE.u_falu.uop_type[rvv_k];
  assign cnpr_rvv_falu_uop_rdy[rvv_k*4 +: 4]  = `CN_RVV_BE.u_falu.falu_uop_rdy[rvv_k];
  assign cnpr_rvv_falu_res_hs[rvv_k*2 + 0]    = `CN_RVV_BE.res_valid_falu[rvv_k];
  assign cnpr_rvv_falu_res_hs[rvv_k*2 + 1]    = `CN_RVV_BE.res_ready_falu[rvv_k];

  wire [`ROB_DEPTH_WIDTH-1:0] iss_re = `CN_RVV_BE.u_falu.falu_uop[rvv_k].rob_entry;
  wire [`ROB_DEPTH_WIDTH-1:0] ret_re = `CN_RVV_BE.u_falu.falu_result[rvv_k].rob_entry;
  wire [`ROB_TAG_WIDTH-1:0]   iss_tag;
  wire [15:0]                 iss_act;
  wire [2:0]                  iss_sew;
  wire [`ROB_TAG_WIDTH-1:0]   ret_tag;
  wire [15:0]                 ret_act;
  wire [2:0]                  ret_sew;
  wire                        ret_last;

  if (CONTEXT_COUNT <= 1) begin : g_ctx1
    assign iss_tag  = cnpr_rvv_rob_tag[0][iss_re];
    assign iss_act  = cnpr_rvv_rob_act[0][iss_re];
    assign iss_sew  = cnpr_rvv_rob_sew[0][iss_re];
    assign ret_tag  = cnpr_rvv_rob_tag[0][ret_re];
    assign ret_act  = cnpr_rvv_rob_act[0][ret_re];
    assign ret_sew  = cnpr_rvv_rob_sew[0][ret_re];
    assign ret_last = cnpr_rvv_rob_last[0][ret_re];
    assign cnpr_rvv_falu_iss_ctx[rvv_k*8 +: 8] = 8'd0;
    assign cnpr_rvv_falu_ret_ctx[rvv_k*8 +: 8] = 8'd0;
  end else begin : g_ctxn
    localparam int CNPR_CW = $clog2(CONTEXT_COUNT);
    wire [CNPR_CW-1:0] iss_c = `CN_RVV_BE.u_falu.falu_uop[rvv_k].owner_id[CNPR_CW-1:0];
    wire [CNPR_CW-1:0] ret_c = `CN_RVV_BE.u_falu.falu_result[rvv_k].owner_id[CNPR_CW-1:0];
    assign iss_tag  = cnpr_rvv_rob_tag[iss_c][iss_re];
    assign iss_act  = cnpr_rvv_rob_act[iss_c][iss_re];
    assign iss_sew  = cnpr_rvv_rob_sew[iss_c][iss_re];
    assign ret_tag  = cnpr_rvv_rob_tag[ret_c][ret_re];
    assign ret_act  = cnpr_rvv_rob_act[ret_c][ret_re];
    assign ret_sew  = cnpr_rvv_rob_sew[ret_c][ret_re];
    assign ret_last = cnpr_rvv_rob_last[ret_c][ret_re];
    assign cnpr_rvv_falu_iss_ctx[rvv_k*8 +: 8] = 8'(`CN_RVV_BE.u_falu.falu_uop[rvv_k].owner_id);
    assign cnpr_rvv_falu_ret_ctx[rvv_k*8 +: 8] = 8'(`CN_RVV_BE.u_falu.falu_result[rvv_k].owner_id);
  end

  assign cnpr_rvv_falu_iss_gen[rvv_k*16 +: 16]     = iss_tag[`CN_TAG_CTX_GEN_MSB:`CN_TAG_CTX_GEN_LSB];
  assign cnpr_rvv_falu_iss_seq[rvv_k*32 +: 32]     = iss_tag[`CN_TAG_OP_SEQ_MSB:`CN_TAG_OP_SEQ_LSB];
  assign cnpr_rvv_falu_iss_rob[rvv_k*8 +: 8]       = 8'(iss_re);
  assign cnpr_rvv_falu_iss_uidx[rvv_k*8 +: 8]      = 8'(`CN_RVV_BE.u_falu.falu_uop[rvv_k].uop_index);
  assign cnpr_rvv_falu_iss_type[rvv_k*4 +: 4]      = `CN_RVV_BE.u_falu.falu_uop_type[rvv_k];
  assign cnpr_rvv_falu_iss_last[rvv_k]             = `CN_RVV_BE.u_falu.falu_uop[rvv_k].last_uop_valid;
  assign cnpr_rvv_falu_iss_actmask[rvv_k*16 +: 16] = iss_act;
  assign cnpr_rvv_falu_iss_sew[rvv_k*4 +: 4]       = {1'b0, iss_sew};

  assign cnpr_rvv_falu_ret_gen[rvv_k*16 +: 16]     = ret_tag[`CN_TAG_CTX_GEN_MSB:`CN_TAG_CTX_GEN_LSB];
  assign cnpr_rvv_falu_ret_seq[rvv_k*32 +: 32]     = ret_tag[`CN_TAG_OP_SEQ_MSB:`CN_TAG_OP_SEQ_LSB];
  assign cnpr_rvv_falu_ret_rob[rvv_k*8 +: 8]       = 8'(ret_re);
  assign cnpr_rvv_falu_ret_last[rvv_k]             = ret_last;
  assign cnpr_rvv_falu_ret_actmask[rvv_k*16 +: 16] = ret_act;
  assign cnpr_rvv_falu_ret_sew[rvv_k*4 +: 4]       = {1'b0, ret_sew};
end

`undef CN_RVV_BE
`else
wire        cnpr_rvv_present /*verilator public_flat*/ = 1'b0;
wire [31:0] cnpr_rvv_dp_lanes /*verilator public_flat*/ = 32'd0;
wire [31:0] cnpr_rvv_rs_lanes /*verilator public_flat*/ = 32'd0;
wire [31:0] cnpr_rvv_vlenb /*verilator public_flat*/ = 32'd0;
wire [2:0]  cnpr_rvv_falu_offer /*verilator public_flat*/ = 3'd0;
wire [8:0]  cnpr_rvv_falu_gates /*verilator public_flat*/ = 9'd0;
wire        cnpr_rvv_falu_ae /*verilator public_flat*/ = 1'b0;
wire [1:0]  cnpr_rvv_falu_rs_vld /*verilator public_flat*/ = 2'd0;
wire [7:0]  cnpr_rvv_falu_uop_type /*verilator public_flat*/ = 8'd0;
wire [7:0]  cnpr_rvv_falu_uop_rdy /*verilator public_flat*/ = 8'd0;
wire [1:0]  cnpr_rvv_falu_pop /*verilator public_flat*/ = 2'd0;
wire [1:0]  cnpr_rvv_falu_unit_vld /*verilator public_flat*/ = 2'd0;
wire [3:0]  cnpr_rvv_falu_res_hs /*verilator public_flat*/ = 4'd0;
wire [1:0]  cnpr_rvv_falu_arb_grant /*verilator public_flat*/ = 2'd0;
wire [15:0] cnpr_rvv_falu_iss_ctx /*verilator public_flat*/ = 16'd0;
wire [31:0] cnpr_rvv_falu_iss_gen /*verilator public_flat*/ = 32'd0;
wire [63:0] cnpr_rvv_falu_iss_seq /*verilator public_flat*/ = 64'd0;
wire [15:0] cnpr_rvv_falu_iss_rob /*verilator public_flat*/ = 16'd0;
wire [15:0] cnpr_rvv_falu_iss_uidx /*verilator public_flat*/ = 16'd0;
wire [7:0]  cnpr_rvv_falu_iss_type /*verilator public_flat*/ = 8'd0;
wire [1:0]  cnpr_rvv_falu_iss_last /*verilator public_flat*/ = 2'd0;
wire [31:0] cnpr_rvv_falu_iss_actmask /*verilator public_flat*/ = 32'd0;
wire [7:0]  cnpr_rvv_falu_iss_sew /*verilator public_flat*/ = 8'd0;
wire [15:0] cnpr_rvv_falu_ret_ctx /*verilator public_flat*/ = 16'd0;
wire [31:0] cnpr_rvv_falu_ret_gen /*verilator public_flat*/ = 32'd0;
wire [63:0] cnpr_rvv_falu_ret_seq /*verilator public_flat*/ = 64'd0;
wire [15:0] cnpr_rvv_falu_ret_rob /*verilator public_flat*/ = 16'd0;
wire [1:0]  cnpr_rvv_falu_ret_last /*verilator public_flat*/ = 2'd0;
wire [31:0] cnpr_rvv_falu_ret_actmask /*verilator public_flat*/ = 32'd0;
wire [7:0]  cnpr_rvv_falu_ret_sew /*verilator public_flat*/ = 8'd0;
`endif
