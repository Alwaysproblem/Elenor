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

`ifdef CN_VME_NATIVE
`ifdef CN_CU_MULTI
`ifndef CN_CU_R5_EXEC
// T043-F: both lane-zero heads before arbitration, slot 0 in the low bits.
// Generation, next sequence and wait reason already have C041 flat taps.
`define CN_WAIT_SCHED u_core.u_core.score.scheduler
// Read downstream of the Tile and generated wrapper, not the stimulus pin.
wire cnpr_rvv_cfg_trial /*verilator public_flat*/ = u_core.u_core.score.io_ctx_cuCfgTrial;
wire [1:0] cnpr_wait_release /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.io_cfgRelease_1, `CN_WAIT_SCHED.io_cfgRelease_0};
wire [1:0] cnpr_wait_bypass /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.cnWaitBypass_1, `CN_WAIT_SCHED.cnWaitBypass_0};
wire [1:0] cnpr_wait_valid /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.io_fetch_1_0_valid, `CN_WAIT_SCHED.io_fetch_0_0_valid};
wire [63:0] cnpr_wait_pc /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.io_fetch_1_0_bits_addr, `CN_WAIT_SCHED.io_fetch_0_0_bits_addr};
wire [63:0] cnpr_wait_inst /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.io_fetch_1_0_bits_inst, `CN_WAIT_SCHED.io_fetch_0_0_bits_inst};
wire [1:0] cnpr_wait_advance /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.io_advanceGen_1, `CN_WAIT_SCHED.io_advanceGen_0};
wire [1:0] cnpr_wait_rvv /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.cnWaitRvv_1, `CN_WAIT_SCHED.cnWaitRvv_0};
wire [1:0] cnpr_wait_cfg /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.io_configInFlight_1, `CN_WAIT_SCHED.io_configInFlight_0};
wire [1:0] cnpr_wait_parked /*verilator public_flat*/ = {
    u_core.u_core.score.retirement_buffer.io_perCtxParkedFlags_1,
    u_core.u_core.score.retirement_buffer.io_perCtxParkedFlags_0};
wire [1:0] cnpr_wait_pending /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.io_rvvOrderedPending_1, `CN_WAIT_SCHED.io_rvvOrderedPending_0};
wire [15:0] cnpr_wait_gate /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.cnWaitGate_1, `CN_WAIT_SCHED.cnWaitGate_0};
wire [2:0] cnpr_wait_lsu_space /*verilator public_flat*/ = `CN_WAIT_SCHED.io_lsuQueueCapacity;
wire cnpr_wait_lsu_ready /*verilator public_flat*/ = `CN_WAIT_SCHED.io_lsuReqReady;
wire [3:0] cnpr_wait_rvv_space /*verilator public_flat*/ = `CN_WAIT_SCHED.io_rvvQueueCapacity;
wire [1:0] cnpr_wait_trap /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.io_robTrapPending_1, `CN_WAIT_SCHED.io_robTrapPending_0};
wire [1:0] cnpr_wait_flags /*verilator public_flat*/ = {
    `CN_WAIT_SCHED.io_flagsInFlight_1, `CN_WAIT_SCHED.io_flagsInFlight_0};
// Dispatch lane i actually fired without an available LSU credit.
wire      cnpr_rvv_lsu_trial /*verilator public_flat*/ =
    u_core.u_core.score.dispatch.io_lsuTrial;
wire [3:0] cnpr_wait_lsu_bypass /*verilator public_flat*/ =
    u_core.u_core.score.dispatch.cnLsuBypass;
`undef CN_WAIT_SCHED
`endif  // !CN_CU_R5_EXEC
`endif  // CN_CU_MULTI

// T037: the same DispatchV2 lanes as cnpr_disp_{valid,pc_flat,opseq_flat}.
// Observe the LSU handshake itself, not the selected fetch-bank pop.
wire [3:0] cnpr_supply_lsu_valid /*verilator public_flat*/ = {
    u_core.u_core.score.dispatch.io_lsu_3_valid, u_core.u_core.score.dispatch.io_lsu_2_valid,
    u_core.u_core.score.dispatch.io_lsu_1_valid, u_core.u_core.score.dispatch.io_lsu_0_valid};
wire [3:0] cnpr_supply_lsu_ready /*verilator public_flat*/ = {
    u_core.u_core.score.dispatch.io_lsu_3_ready, u_core.u_core.score.dispatch.io_lsu_2_ready,
    u_core.u_core.score.dispatch.io_lsu_1_ready, u_core.u_core.score.dispatch.io_lsu_0_ready};
wire cnpr_supply_geometry /*verilator public_flat*/ =
    BANK_COUNT == 16 && c031_lsu_pkg::VEC_BYTES == 32 && `ROB_TAG_WIDTH == 64 &&
    `CN_CONTEXT_COUNT == CONTEXT_COUNT && u_lsu.VEC_PIECES == 4;

// The native simulation emission has TB_SUPPORT: uop_pc is the command PC.
// Keep the unaccepted front of the queue, including hazards and prefix gates.
`define CN_SUP_DP `CN_RVV_BE.u_dispatch
wire [`NUM_DP_UOP-1:0] cnpr_supply_dp_valid /*verilator public_flat*/;
wire [`NUM_DP_UOP-1:0] cnpr_supply_dp_falu /*verilator public_flat*/;
wire [7:0]  cnpr_supply_dp_ctx [`NUM_DP_UOP] /*verilator public_flat*/;
wire [63:0] cnpr_supply_dp_tag [`NUM_DP_UOP] /*verilator public_flat*/;
wire [31:0] cnpr_supply_dp_pc [`NUM_DP_UOP] /*verilator public_flat*/;
wire [7:0]  cnpr_supply_dp_idx [`NUM_DP_UOP] /*verilator public_flat*/;
wire [`NUM_DP_UOP-1:0] cnpr_supply_dp_last /*verilator public_flat*/;
wire [`NUM_DP_UOP-1:0] cnpr_supply_raw_rob /*verilator public_flat*/;
wire [`NUM_DP_UOP-1:0] cnpr_supply_raw_lane /*verilator public_flat*/;
wire [`NUM_DP_UOP-1:0] cnpr_supply_vr_limit /*verilator public_flat*/;
wire [`NUM_DP_UOP-1:0] cnpr_supply_offer /*verilator public_flat*/ = `CN_SUP_DP.u_ctrl.uop_valid;
wire [`NUM_DP_UOP-1:0] cnpr_supply_rob_ready /*verilator public_flat*/ = `CN_RVV_BE.uop_ready_rob2dp;
wire [`NUM_DP_UOP-1:0] cnpr_supply_rs_ready /*verilator public_flat*/ = `CN_SUP_DP.u_ctrl.rs_ready;
wire [`NUM_DP_UOP-1:0] cnpr_supply_fire /*verilator public_flat*/ = `CN_SUP_DP.uop_ready_dp2uop;
for (genvar i = 0; i < `NUM_DP_UOP; i++) begin : g_supply_dp
  assign cnpr_supply_dp_falu[i] = g_rvv_svc_dp[i].rvv_is_falu;
  assign cnpr_supply_dp_valid[i] = `CN_SUP_DP.uop_valid_uop2dp[i] &&
      (g_rvv_svc_dp[i].rvv_is_falu || g_rvv_svc_dp[i].rvv_eu == 5'(LSU));
  assign cnpr_supply_dp_ctx[i] = 8'(`CN_SUP_DP.uop_uop2dp[i].owner_id);
  assign cnpr_supply_dp_tag[i] = `CN_SUP_DP.uop_uop2dp[i].rob_tag;
  assign cnpr_supply_dp_pc[i] = `CN_SUP_DP.uop_uop2dp[i].uop_pc;
  assign cnpr_supply_dp_idx[i] = 8'(`CN_SUP_DP.uop_uop2dp[i].uop_index);
  assign cnpr_supply_dp_last[i] = `CN_SUP_DP.uop_uop2dp[i].last_uop_valid;
  assign cnpr_supply_raw_rob[i] =
      `CN_SUP_DP.u_ctrl.raw_uop_rob[i].vs1_wait || `CN_SUP_DP.u_ctrl.raw_uop_rob[i].vs2_wait ||
      `CN_SUP_DP.u_ctrl.raw_uop_rob[i].vd_wait  || `CN_SUP_DP.u_ctrl.raw_uop_rob[i].v0_wait;
  if (i == 0) begin : g_first
    assign cnpr_supply_raw_lane[i] = 1'b0;
  end else begin : g_after
    assign cnpr_supply_raw_lane[i] =
        `CN_SUP_DP.u_ctrl.raw_uop_uop[i].vs1_wait || `CN_SUP_DP.u_ctrl.raw_uop_uop[i].vs2_wait ||
        `CN_SUP_DP.u_ctrl.raw_uop_uop[i].vd_wait  || `CN_SUP_DP.u_ctrl.raw_uop_uop[i].v0_wait;
  end
  assign cnpr_supply_vr_limit[i] = (i == `NUM_DP_UOP-1) && `CN_SUP_DP.u_ctrl.arch_hazard.vr_limit;
end
`undef CN_SUP_DP

// One shared DBus, then per-Context W4 ports. Owner wires below carry the
// exact c031_lsu_pkg::owner_t layout, including all 32 bits of ctx_slot.
wire cnpr_supply_bus_valid /*verilator public_flat*/ = vdbus_valid;
wire cnpr_supply_bus_ready /*verilator public_flat*/ = vdbus_ready;
wire [87:0] cnpr_supply_bus_owner /*verilator public_flat*/ = vdbus_owner;
wire [31:0] cnpr_supply_bus_pc /*verilator public_flat*/ = vdbus_pc;
wire [31:0] cnpr_supply_bus_addr /*verilator public_flat*/ = vdbus_addr;
wire cnpr_supply_bus_write /*verilator public_flat*/ = vdbus_write;
wire [31:0] cnpr_supply_bus_mask /*verilator public_flat*/ = vdbus_wmask;
wire [255:0] cnpr_supply_bus_rdata /*verilator public_flat*/ = vdbus_rdata;
wire [2:0] cnpr_supply_state /*verilator public_flat*/ = u_vec_bridge.st;
wire [CONTEXT_COUNT-1:0] cnpr_supply_outstanding /*verilator public_flat*/ = vec_outstanding;
wire [CONTEXT_COUNT-1:0] cnpr_supply_launch /*verilator public_flat*/ = vec_valid;
wire [CONTEXT_COUNT-1:0] cnpr_supply_launch_ready /*verilator public_flat*/ = vec_ready;
wire [87:0] cnpr_supply_launch_owner [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_launch_pc [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_launch_addr [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cnpr_supply_launch_write /*verilator public_flat*/;
wire [31:0] cnpr_supply_launch_mask [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cnpr_supply_reply /*verilator public_flat*/ = vec_rsp_valid;
wire [CONTEXT_COUNT-1:0] cnpr_supply_reply_ready /*verilator public_flat*/ = vec_rsp_ready;
wire [87:0] cnpr_supply_reply_owner [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_reply_mask [CONTEXT_COUNT] /*verilator public_flat*/;
wire [1:0] cnpr_supply_reply_status [CONTEXT_COUNT] /*verilator public_flat*/;
wire [3:0] cnpr_supply_reply_error [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_reply_data [CONTEXT_COUNT][8] /*verilator public_flat*/;
`ifdef CN_CU_EXEC_N1
wire cnpr_supply_injected /*verilator public_flat*/ = cu_hold_rsp;
`endif

wire [CONTEXT_COUNT-1:0] cnpr_supply_eligible /*verilator public_flat*/ = u_lsu.vec_elig;
wire [CONTEXT_COUNT-1:0] cnpr_supply_selected /*verilator public_flat*/ = u_lsu.vec_on;
wire [CONTEXT_COUNT-1:0] cnpr_supply_bank_ready /*verilator public_flat*/ = u_lsu.breq_ready;
wire [CONTEXT_COUNT-1:0] cnpr_supply_accepted /*verilator public_flat*/ = u_lsu.vec_acc;
wire [CONTEXT_COUNT-1:0] cnpr_supply_held /*verilator public_flat*/ = u_lsu.vec_own;
wire [CONTEXT_COUNT-1:0] cnpr_supply_data_fire /*verilator public_flat*/ = u_lsu.vec_own &
    ((u_lsu.br_valid & u_lsu.br_ready) | (u_lsu.bw_valid & u_lsu.bw_ready));
wire [CONTEXT_COUNT-1:0] cnpr_supply_done /*verilator public_flat*/ = u_lsu.vec_done;
wire [CONTEXT_COUNT-1:0] cnpr_supply_finish /*verilator public_flat*/ = u_lsu.vec_rel;

// T043-G: the W4 final-read gate of this edge and the selector as its consumer
// (the LSU input) carries it; compile-checked zeros outside CN_CU_MULTI.
`ifdef CN_CU_MULTI
wire [CONTEXT_COUNT-1:0] cnpr_supply_read_publish /*verilator public_flat*/ =
    u_lsu.vec_read_publish;
wire cnpr_rvv_read_trial /*verilator public_flat*/ = u_lsu.vec_finish_read_i;
`else
wire [CONTEXT_COUNT-1:0] cnpr_supply_read_publish /*verilator public_flat*/ =
    {CONTEXT_COUNT{1'b0}};
wire cnpr_rvv_read_trial /*verilator public_flat*/ = 1'b0;
`endif

wire [87:0] cnpr_supply_bank_owner [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cnpr_supply_txn [CONTEXT_COUNT] /*verilator public_flat*/;
wire [63:0] cnpr_supply_epoch [CONTEXT_COUNT] /*verilator public_flat*/;
wire [4:0] cnpr_supply_count [CONTEXT_COUNT] /*verilator public_flat*/;
wire [3:0] cnpr_supply_bank [CONTEXT_COUNT][4] /*verilator public_flat*/;
wire [15:0] cnpr_supply_addr [CONTEXT_COUNT][4] /*verilator public_flat*/;
wire [16:0] cnpr_supply_len [CONTEXT_COUNT][4] /*verilator public_flat*/;
wire [15:0] cnpr_supply_conflicts [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_base [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_spm [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_stripe [CONTEXT_COUNT] /*verilator public_flat*/;

wire [CONTEXT_COUNT-1:0] cnpr_supply_scalar /*verilator public_flat*/ = smem_req_valid;
wire [CONTEXT_COUNT-1:0] cnpr_supply_scalar_ready /*verilator public_flat*/ = smem_req_ready;
wire [87:0] cnpr_supply_scalar_owner [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_scalar_pc [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_scalar_addr [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cnpr_supply_scalar_write /*verilator public_flat*/;
wire [2:0] cnpr_supply_scalar_bytes [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cnpr_supply_response /*verilator public_flat*/ = smem_rsp_valid;
wire [CONTEXT_COUNT-1:0] cnpr_supply_response_ready /*verilator public_flat*/ = smem_rsp_ready;
wire [87:0] cnpr_supply_response_owner [CONTEXT_COUNT] /*verilator public_flat*/;
wire [31:0] cnpr_supply_response_pc [CONTEXT_COUNT] /*verilator public_flat*/;
wire [CONTEXT_COUNT-1:0] cnpr_supply_response_write /*verilator public_flat*/ = smem_rsp_write;
wire [1:0] cnpr_supply_response_status [CONTEXT_COUNT] /*verilator public_flat*/;
wire [3:0] cnpr_supply_response_error [CONTEXT_COUNT] /*verilator public_flat*/;

for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_supply_ctx
  assign cnpr_supply_launch_owner[c] = vec_req[c].owner;
  assign cnpr_supply_launch_pc[c] = vec_req[c].pc;
  assign cnpr_supply_launch_addr[c] = vec_req[c].address;
  assign cnpr_supply_launch_write[c] = vec_req[c].write;
  assign cnpr_supply_launch_mask[c] = vec_req[c].wmask;
  assign cnpr_supply_reply_owner[c] = vec_rsp[c].owner;
  assign cnpr_supply_reply_mask[c] = vec_rsp[c].bmask;
  assign cnpr_supply_reply_status[c] = vec_rsp[c].final_state;
  assign cnpr_supply_reply_error[c] = vec_rsp[c].error;
  for (genvar w = 0; w < 8; w++) begin : g_word
    assign cnpr_supply_reply_data[c][w] = vec_rsp[c].data[32*w +: 32];
  end

  assign cnpr_supply_bank_owner[c] = u_lsu.v_owner[c];
  assign cnpr_supply_txn[c] = u_lsu.vec_on[c] ? u_lsu.breq_txn[c] :
                              u_lsu.vec_own[c] ? u_lsu.v_txn[c] : '0;
  assign cnpr_supply_epoch[c] = u_lsu.vec_on[c] ? u_lsu.breq_generation[c] :
                                u_lsu.vec_own[c] ? u_lsu.v_bgen[c] : '0;
  assign cnpr_supply_count[c] = u_lsu.vec_on[c] ? u_lsu.breq_segcnt[c] : '0;
  for (genvar p = 0; p < 4; p++) begin : g_part
    assign cnpr_supply_bank[c][p] = u_lsu.breq_bank[c][p];
    assign cnpr_supply_addr[c][p] = u_lsu.breq_addr[c][p];
    assign cnpr_supply_len[c][p] = u_lsu.breq_len[c][p];
  end
  // l1_bank starts with outstanding reservations, then folds in each
  // lower-numbered port's actual accept (including scalar/MFE traffic).
  wire [15:0] lower = (c == 1 && u_lsu.ubank.req_accept[0]) ? u_lsu.ubank.req_mask[0] : '0;
  assign cnpr_supply_conflicts[c] = u_lsu.vec_on[c] ?
      (u_lsu.ubank.req_mask[c] & (u_lsu.ubank.inv_reserved_mask | lower)) : '0;
  assign cnpr_supply_base[c] = u_lsu.c_windows[c][0].base;
  assign cnpr_supply_spm[c] = u_lsu.c_windows[c][0].spm_base;
  assign cnpr_supply_stripe[c] = u_lsu.c_windows[c][0].stripe_bytes;

  assign cnpr_supply_scalar_owner[c] = lsu_req[c].owner;
  assign cnpr_supply_scalar_pc[c] = lsu_req[c].pc;
  assign cnpr_supply_scalar_addr[c] = lsu_req[c].address;
  assign cnpr_supply_scalar_write[c] = lsu_req[c].write;
  assign cnpr_supply_scalar_bytes[c] = lsu_req[c].byte_count;
  assign cnpr_supply_response_owner[c] = {smem_rsp_owner_slot[c*32 +: 32],
      smem_rsp_owner_gen[c*16 +: 16], smem_rsp_owner_seq[c*32 +: 32], smem_rsp_owner_subop[c*8 +: 8]};
  assign cnpr_supply_response_pc[c] = smem_rsp_pc[c*32 +: 32];
  assign cnpr_supply_response_status[c] = smem_rsp_final[c*2 +: 2];
  assign cnpr_supply_response_error[c] = smem_rsp_err[c*4 +: 4];
end
`endif  // CN_VME_NATIVE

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
