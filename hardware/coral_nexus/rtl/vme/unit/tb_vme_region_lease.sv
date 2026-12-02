// tb_vme_region_lease.sv — C044 (W3-03) Verilator unit testbench for
// `vme_region_lease.sv` integrated with REAL post-0301 `RvvCore` (RvvFrontEnd
// E2 accept-consume + ctx_config_state_o mode_snapshot + ZVT_ON) and REAL C033
// `event_table` (EV_KIND_REGION_DONE reliable completion records).
//
// Exercises all 12 mandatory C044 injection cases (normal / contention /
// conflict / redirect / cancel-fault across grant / park / wake / state_free /
// region_done / fail-terminal) plus 1 N=2 interface RR-free-instance sanity
// check (explicitly tagged as N>1 interface-only per D-29).
//
// Emits structured JSON between ===C044_REGION_JSON_BEGIN=== and
// ===C044_REGION_JSON_END=== for `tb_driver.py` and `test_w3_c044.py`.
`timescale 1ns/1ps
`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_vme_region_lease;
  import vme_region_pkg::*;
  import c033_event_pkg::*;

  localparam int unsigned CTX    = 2;
  localparam int unsigned NLANES = 4;
  localparam int unsigned INSTS  = 1;

  logic clk;
  logic rstn;

  initial clk = 1'b0;
  always #5 clk = ~clk;

  // ---------------------------------------------------------------------------
  // Helper: pack RVVConfigState into 64-bit mode_snapshot for waiter record
  // ---------------------------------------------------------------------------
  function automatic logic [63:0] pack_mode_snapshot(input RVVConfigState cfg);
    logic [63:0] s;
    s = 64'd0;
    s[7:0]   = cfg.vl[7:0];
    s[10:8]  = cfg.sew;
    s[13:11] = cfg.lmul;
    s[14]    = cfg.vill;
    s[15]    = cfg.ta;
    s[16]    = cfg.ma;
    s[18:17] = cfg.xrm;
`ifdef ZVT_ON
    s[19]    = cfg.altfmt;
    s[21:20] = cfg.mtwiden;
    s[24:22] = cfg.tk;
    s[38:25] = cfg.tm;
`endif
    return s;
  endfunction

  function automatic string phase_to_terminal(input logic [2:0] ph);
    case (ph)
      PHASE_IDLE:        return "idle";
      PHASE_PARKED:      return "parked";
      PHASE_GRANTED:     return "granted";
      PHASE_ACTIVE:      return "active";
      PHASE_END_DRAIN:   return "end_drain";
      PHASE_REGION_DONE: return "region_done";
      PHASE_CANCEL_DRAIN:return "cancel_drain";
      PHASE_FAILED:      return "FAILED";
      default:           return "unknown";
    endcase
  endfunction

  function automatic string ev_status_str(input event_status_t st);
    case (st)
      EV_PENDING: return "PENDING";
      EV_DONE:    return "EV_DONE";
      EV_ERROR:   return "EV_ERROR";
      EV_TIMEOUT: return "EV_TIMEOUT";
      EV_RESET:   return "EV_RESET";
      default:    return "UNKNOWN";
    endcase
  endfunction

  // ---------------------------------------------------------------------------
  // Instance 1: REAL post-0301 RvvCore (N=4, CONTEXT_COUNT=2, ZVT_ON)
  // ---------------------------------------------------------------------------
  logic [0:0]                                rvv_ctx_select;
  logic [CTX-1:0]                            rvv_ctx_reset;
  logic [CTX-1:0]                            rvv_vstart_upd_vld;
  logic [CTX-1:0][`VSTART_WIDTH-1:0]         rvv_vstart_upd_data;
  logic [`VCSR_VXRM_WIDTH-1:0]               rvv_vxrm;
  logic [`VCSR_VXSAT_WIDTH-1:0]              rvv_vxsat;
  logic [2:0]                                rvv_frm;
  logic                                      rvv_flush;
  logic [CTX-1:0]                            rvv_ctx_flush;
  logic [CTX-1:0]                            rvv_ctx_cancel;
  logic [CTX-1:0][15:0]                      rvv_ctx_gen;
  logic [NLANES-1:0]                         rvv_inst_valid;
  RVVInstruction [NLANES-1:0]                rvv_inst_data;
  logic [NLANES-1:0]                         rvv_inst_ready;
  logic [(2*NLANES)-1:0]                     rvv_reg_read_valid;
  logic [(2*NLANES)-1:0][31:0]               rvv_reg_read_data;
  logic [NLANES-1:0][31:0]                   rvv_freg_read_data;

  RVVConfigState                             rvv_ctx_cfg_state [CTX];
  logic [NLANES-1:0]                         rvv_e2_accept_valid;
  logic [NLANES-1:0][0:0]                    rvv_e2_accept_ctx;
  logic [NLANES-1:0]                         rvv_e2_accept_is_tile;
  logic [NLANES-1:0][`ROB_TAG_WIDTH-1:0]     rvv_e2_accept_rob_tag;
  logic [CTX-1:0]                            rvv_e2_parked_accept_err;
  logic                                      rvv_vme_rt_vld;
  VMERT_t                                    rvv_vme_rt;
  logic [`CN_OWNER_ID_WIDTH-1:0]             rvv_vme_rt_owner;
  logic                                      rvv_trap_valid;
  logic [2:0]                                rvv_trap_reason;
  logic [CTX-1:0]                            rvv_rob_empty_ctx;

  // Unused RvvCore outputs
  logic [NLANES-1:0]                         unused_reg_wr_vld;
  logic [NLANES-1:0][4:0]                    unused_reg_wr_addr;
  logic [NLANES-1:0][31:0]                   unused_reg_wr_data;
  logic [NLANES-1:0][`ROB_TAG_WIDTH-1:0]     unused_reg_wr_tag;
  logic [NLANES-1:0]                         unused_cfg_vld;
  logic [NLANES-1:0][`ROB_TAG_WIDTH-1:0]     unused_cfg_tag;
  logic [NLANES-1:0]                         unused_cfg_wr_vl, unused_cfg_wr_vt, unused_cfg_wr_mt;
  logic [NLANES-1:0][`VL_WIDTH-1:0]          unused_cfg_vl;
  logic [NLANES-1:0][31:0]                   unused_cfg_vt, unused_cfg_mt;
  logic                                      unused_ard_vld, unused_afrd_vld;
  logic [4:0]                                unused_ard_addr, unused_afrd_addr;
  logic [31:0]                               unused_ard_data, unused_afrd_data;
  logic [`ROB_TAG_WIDTH-1:0]                 unused_ard_tag, unused_afrd_tag;
  logic [`NUM_LSU-1:0]                       unused_lsu_vld, unused_lsu_iv, unused_lsu_vv, unused_lsu_v0v;
  logic [`NUM_LSU-1:0][4:0]                  unused_lsu_ia, unused_lsu_va;
  logic [`NUM_LSU-1:0][`VLEN-1:0]            unused_lsu_id, unused_lsu_vd;
  logic [`NUM_LSU-1:0][`VLENB-1:0]           unused_lsu_v0d;
  logic [`NUM_LSU-1:0]                       unused_lsu_rdy;
  logic                                      unused_vcsr_vld;
  RVVConfigState                             unused_vcsr, unused_cfg_st;
  logic                                      unused_cfg_st_vld, unused_rvv_idle;
  logic [NLANES-1:0]                         unused_mtype_vld;
  logic [NLANES-1:0][31:0]                   unused_mtype_data;
  logic [NLANES-1:0][`ROB_TAG_WIDTH-1:0]     unused_mtype_tag;
  logic [$clog2(2*NLANES+1)-1:0]             unused_qcap;
  logic [`NUM_RT_UOP-1:0]                    unused_rt_vld;
  ROB2RT_t [`NUM_RT_UOP-1:0]                 unused_rt_rob;
  RVVInstruction                             unused_trap_data;
  logic [`NUM_RT_UOP-1:0]                    unused_fl_vld, unused_fl_vx;
  logic [`NUM_RT_UOP-1:0][`ROB_TAG_WIDTH-1:0]unused_fl_tag;
  logic [`NUM_RT_UOP-1:0][4:0]               unused_fl_ff;
  logic [`NUM_RT_UOP-1:0][`CN_OWNER_ID_WIDTH-1:0] unused_fl_own;
  logic [CTX-1:0][4:0]                       unused_ctx_ff;
  logic [CTX-1:0]                            unused_ctx_vx;
  logic [NLANES-1:0]                         unused_mc_vld;
  RVVConfigState                             unused_mc_st [NLANES];
  logic [NLANES-1:0][0:0]                    unused_mc_ctx;
  logic [`NUM_LSU-1:0][`CN_OWNER_ID_WIDTH-1:0] unused_lsu_own;
  logic [`NUM_LSU-1:0][`ROB_TAG_WIDTH-1:0]   unused_lsu_rtag;
  logic [`NUM_LSU-1:0][`ROB_DEPTH_WIDTH-1:0] unused_lsu_rent;
  logic [`NUM_LSU-1:0][`CN_FLUSH_GEN_WIDTH-1:0] unused_lsu_fgen;
  logic [`NUM_LSU-1:0][15:0]                 unused_lsu_cgen;
  logic [`NUM_LSU-1:0]                       unused_lsu_isst;
  logic [CTX-1:0][5:0]                       unused_lsu_inf;
  logic [CTX-1:0]                            unused_lsu_sdrop, unused_cancel_act;
  logic                                      unused_lsu_unm;
`ifdef ZVT_ON
  logic [`NUM_BLK-1:0]                       unused_zfl_vld;
  logic [`NUM_BLK-1:0][`ROB_TAG_WIDTH-1:0]   unused_zfl_tag;
  logic [`NUM_BLK-1:0][4:0]                  unused_zfl_ff;
  logic                                      unused_v2l_vld, unused_l2v_rdy, unused_vme_lsu_err;
  logic [`VLEN-1:0]                          unused_v2l_data;
  logic [`CN_OWNER_ID_WIDTH-1:0]             unused_v2l_own;
  logic [`ROB_TAG_WIDTH-1:0]                 unused_v2l_rtag;
  logic [`ROB_DEPTH_WIDTH-1:0]               unused_v2l_rent;
  logic [`CN_FLUSH_GEN_WIDTH-1:0]            unused_v2l_fgen;
  logic [15:0]                               unused_v2l_cgen;
`endif

  // ---------------------------------------------------------------------------
  // Instance 2: REAL `vme_region_lease` (CONTEXT_COUNT=2, INSTANCES=1)
  // ---------------------------------------------------------------------------
  logic [CTX-1:0][63:0] dut_ctx_gen;
  logic [CTX-1:0]       dut_ctx_adv_gen, dut_ctx_redirect, dut_ctx_cancel, dut_ctx_fault;
  logic [CTX-1:0]       dut_decl_wr_vld;
  logic [CTX-1:0][2:0]  dut_decl_wr_kind;
  logic [CTX-1:0][7:0]  dut_decl_wr_cid;
  logic [CTX-1:0]       dut_end_accept;

  logic [CTX-1:0]       dut_e1_req_vld;
  logic [CTX-1:0][63:0] dut_e1_head_seq;
  logic [CTX-1:0][63:0] dut_e1_mode_snap;
  logic [CTX-1:0]       dut_e1_grant, dut_e1_park, dut_e1_allow;
  logic [CTX-1:0][0:0]  dut_e1_grant_inst;
  logic [CTX-1:0][63:0] dut_e1_grant_rid;

  // E2 fed DIRECTLY from real RvvCore.e2_accept_* (plus optional TB override
  // only for fault-injection negative checks where RvvCore didn't emit)
  logic [CTX-1:0]       tb_e2_override_vld;
  logic [CTX-1:0][2:0]  tb_e2_override_cnt;
  logic [CTX-1:0]       dut_e2_accept_vld;
  logic [CTX-1:0][2:0]  dut_e2_accept_cnt;

  logic [CTX-1:0]       dut_op_settle_vld;
  logic [CTX-1:0][2:0]  dut_op_settle_cnt;
  logic [CTX-1:0]       dut_state_free, dut_rdone_req;

  logic [CTX-1:0]       dut_w6_rdone_vld, dut_w6_rdone_ack;
  logic [CTX-1:0][63:0] dut_w6_rdone_id, dut_w6_rdone_gen;
  logic [CTX-1:0]       dut_w6_fail_vld, dut_w6_fail_ack;
  logic [CTX-1:0][63:0] dut_w6_fail_id, dut_w6_fail_gen;
  logic [CTX-1:0][4:0]  dut_w6_fail_code;

  logic [CTX-1:0]       dut_region_busy, dut_region_ended, dut_wake_pulse;
  logic [CTX-1:0][0:0]  dut_wake_inst;
  logic [CTX-1:0][63:0] dut_wake_rid;
  logic [CTX-1:0]       dut_oblig_closed, dut_reusable, dut_reuse_blocked;
  logic [CTX-1:0]       dut_fault_vld;
  logic [CTX-1:0][4:0]  dut_fault_code;
  logic [CTX-1:0][2:0]  dut_phase;
  logic [CTX-1:0]       dut_pending_vld;
  logic [CTX-1:0][2:0]  dut_pending_kind;
  logic [CTX-1:0][6:0]  dut_unsettled;
  logic [CTX-1:0][63:0] dut_ctx_rid;
  logic [CTX-1:0]       dut_sfree_seen, dut_drain_act;
  logic [CTX-1:0][63:0] dut_drain_gen;
  logic [CTX-1:0]       dut_waiter_bmap;
  logic [1:0]           dut_waiter_cnt;
  logic [CTX-1:0][63:0] dut_waiter_tick, dut_waiter_seq, dut_waiter_snap, dut_waiter_gen;
  logic [INSTS-1:0]     dut_inst_busy;
  logic [INSTS-1:0][0:0]dut_inst_owner;
  logic [INSTS-1:0][63:0] dut_inst_ogen, dut_inst_rid, dut_inst_lgrant;
  logic [31:0]          pmu_grant, pmu_park, pmu_wake, pmu_sfree, pmu_rdone;
  logic [31:0]          pmu_fail_term, pmu_fault, pmu_consume, pmu_rclr, pmu_gsettle;

  // Wire RvvCore.ctx_config_state_o -> dut_e1_mode_snap
  always_comb begin
    for (int c = 0; c < CTX; c++) begin
      dut_e1_mode_snap[c] = pack_mode_snapshot(rvv_ctx_cfg_state[c]);
    end
  end

  // Wire RvvCore.e2_accept_* -> dut_e2_accept_* (exact E2 consume beat!)
  always_comb begin
    for (int c = 0; c < CTX; c++) begin
      int cnt;
      cnt = 0;
      for (int i = 0; i < NLANES; i++) begin
        if (rvv_e2_accept_valid[i] && rvv_e2_accept_is_tile[i] && (int'(rvv_e2_accept_ctx[i]) == c)) begin
          cnt = cnt + 1;
        end
      end
      if (tb_e2_override_vld[c]) begin
        dut_e2_accept_vld[c] = 1'b1;
        dut_e2_accept_cnt[c] = tb_e2_override_cnt[c];
      end else begin
        dut_e2_accept_vld[c] = (cnt > 0);
        dut_e2_accept_cnt[c] = cnt[2:0];
      end
    end
  end

  RvvCore #(.N(NLANES), .CONTEXT_COUNT(CTX)) u_rvv (
    .clk                         (clk),
    .rstn                        (rstn),
    .ctx_select                  (rvv_ctx_select),
    .ctx_reset                   (rvv_ctx_reset),
    .vstart_update_valid         (rvv_vstart_upd_vld),
    .vstart_update_data          (rvv_vstart_upd_data),
    .vxrm                        (rvv_vxrm),
    .vxsat                       (rvv_vxsat),
    .frm                         (rvv_frm),
    .flush                       (rvv_flush),
    .ctx_flush                   (rvv_ctx_flush),
    .ctx_cancel                  (rvv_ctx_cancel),
    .inst_valid                  (rvv_inst_valid),
    .inst_data                   (rvv_inst_data),
    .inst_ready                  (rvv_inst_ready),
    .reg_read_valid              (rvv_reg_read_valid),
    .reg_read_data               (rvv_reg_read_data),
    .freg_read_data              (rvv_freg_read_data),
    .reg_write_valid             (unused_reg_wr_vld),
    .reg_write_addr              (unused_reg_wr_addr),
    .reg_write_data              (unused_reg_wr_data),
    .reg_write_tag               (unused_reg_wr_tag),
    .cfg_valid                   (unused_cfg_vld),
    .cfg_tag                     (unused_cfg_tag),
    .cfg_wr_vl                   (unused_cfg_wr_vl),
    .cfg_wr_vtype                (unused_cfg_wr_vt),
    .cfg_wr_mtype                (unused_cfg_wr_mt),
    .cfg_vl                      (unused_cfg_vl),
    .cfg_vtype                   (unused_cfg_vt),
    .cfg_mtype                   (unused_cfg_mt),
    .async_rd_valid              (unused_ard_vld),
    .async_rd_addr               (unused_ard_addr),
    .async_rd_data               (unused_ard_data),
    .async_rd_tag                (unused_ard_tag),
    .async_rd_ready              (1'b1),
    .async_frd_valid             (unused_afrd_vld),
    .async_frd_addr              (unused_afrd_addr),
    .async_frd_data              (unused_afrd_data),
    .async_frd_tag               (unused_afrd_tag),
    .async_frd_ready             (1'b1),
    .uop_lsu_valid_rvv2lsu       (unused_lsu_vld),
    .uop_lsu_idx_valid_rvv2lsu   (unused_lsu_iv),
    .uop_lsu_idx_addr_rvv2lsu    (unused_lsu_ia),
    .uop_lsu_idx_data_rvv2lsu    (unused_lsu_id),
    .uop_lsu_vregfile_valid_rvv2lsu(unused_lsu_vv),
    .uop_lsu_vregfile_addr_rvv2lsu(unused_lsu_va),
    .uop_lsu_vregfile_data_rvv2lsu(unused_lsu_vd),
    .uop_lsu_v0_valid_rvv2lsu    (unused_lsu_v0v),
    .uop_lsu_v0_data_rvv2lsu     (unused_lsu_v0d),
    .uop_lsu_ready_lsu2rvv       ('1),
    .uop_lsu_valid_lsu2rvv       ('0),
    .uop_lsu_addr_lsu2rvv        ('0),
    .uop_lsu_wdata_lsu2rvv       ('0),
    .uop_lsu_last_lsu2rvv        ('0),
    .uop_lsu_ff_tail_index_lsu2rvv('0),
    .uop_lsu_ready_rvv2lsu       (unused_lsu_rdy),
    .vcsr_valid                  (unused_vcsr_vld),
    .vector_csr                  (unused_vcsr),
    .vcsr_ready                  (1'b1),
    .config_state_valid          (unused_cfg_st_vld),
    .config_state                (unused_cfg_st),
    .vme_mtype_valid_o           (unused_mtype_vld),
    .vme_mtype_data_o            (unused_mtype_data),
    .vme_mtype_tag_o             (unused_mtype_tag),
    .rvv_idle                    (unused_rvv_idle),
    .queue_capacity              (unused_qcap),
    .rd_valid_rob2rt_o           (unused_rt_vld),
    .rd_rob2rt_o                 (unused_rt_rob),
    .trap_valid_o                (rvv_trap_valid),
    .trap_data_o                 (unused_trap_data),
    .cn_flags_valid_o            (unused_fl_vld),
    .cn_flags_tag_o              (unused_fl_tag),
    .cn_fflags_o                 (unused_fl_ff),
    .cn_vxsat_o                  (unused_fl_vx),
`ifdef ZVT_ON
    .cn_zvt_flags_valid_o        (unused_zfl_vld),
    .cn_zvt_flags_tag_o          (unused_zfl_tag),
    .cn_zvt_fflags_o             (unused_zfl_ff),
    .uop_vme2lsu_valid           (unused_v2l_vld),
    .uop_vme2lsu_data            (unused_v2l_data),
    .uop_vme2lsu_ready           (1'b1),
    .uop_lsu2vme_valid           (1'b0),
    .uop_lsu2vme_data            ('0),
    .uop_lsu2vme_ready           (unused_l2v_rdy),
    .vmeRtVld_o                  (rvv_vme_rt_vld),
    .vmeRt_o                     (rvv_vme_rt),
    .vmeRtRdy_i                  (1'b1),
    .uop_vme2lsu_owner_id        (unused_v2l_own),
    .uop_vme2lsu_rob_tag         (unused_v2l_rtag),
    .uop_vme2lsu_rob_entry       (unused_v2l_rent),
    .uop_vme2lsu_flush_gen       (unused_v2l_fgen),
    .uop_vme2lsu_ctx_gen         (unused_v2l_cgen),
    .vme_lsu_owner_err_o         (unused_vme_lsu_err),
`endif
    .ctx_config_state_o          (rvv_ctx_cfg_state),
    .mode_check_valid_o          (unused_mc_vld),
    .mode_check_state_o          (unused_mc_st),
    .mode_check_ctx_o            (unused_mc_ctx),
    .mode_policy_reject_i        ('0),
    .trap_reason_o               (rvv_trap_reason),
    .cn_flags_owner_o            (unused_fl_own),
    .cn_ctx_fflags_o             (unused_ctx_ff),
    .cn_ctx_vxsat_o              (unused_ctx_vx),
    .ctx_gen                     (rvv_ctx_gen),
    .uop_lsu_owner_id_rvv2lsu    (unused_lsu_own),
    .uop_lsu_rob_tag_rvv2lsu     (unused_lsu_rtag),
    .uop_lsu_rob_entry_rvv2lsu   (unused_lsu_rent),
    .uop_lsu_flush_gen_rvv2lsu   (unused_lsu_fgen),
    .uop_lsu_ctx_gen_rvv2lsu     (unused_lsu_cgen),
    .uop_lsu_is_store_rvv2lsu    (unused_lsu_isst),
    .lsu_inflight_cnt_o          (unused_lsu_inf),
    .lsu_stale_gen_drop_o        (unused_lsu_sdrop),
    .lsu_unmatched_rsp_o         (unused_lsu_unm),
    .rob_empty_ctx_o             (rvv_rob_empty_ctx),
    .ctx_cancel_active_o         (unused_cancel_act),
    .e1_region_parked_i          (dut_waiter_bmap | dut_e1_park),
    .e2_accept_valid_o           (rvv_e2_accept_valid),
    .e2_accept_ctx_o             (rvv_e2_accept_ctx),
    .e2_accept_is_tile_o         (rvv_e2_accept_is_tile),
    .e2_accept_rob_tag_o         (rvv_e2_accept_rob_tag),
    .e2_parked_accept_err_o      (rvv_e2_parked_accept_err),
    .vme_rt_owner_o              (rvv_vme_rt_owner)
  );

  vme_region_lease #(
    .CONTEXT_COUNT(CTX),
    .INSTANCES(INSTS)
  ) u_dut (
    .clk_i                    (clk),
    .rst_ni                   (rstn),
    .ctx_gen_i                (dut_ctx_gen),
    .ctx_advance_gen_i        (dut_ctx_adv_gen),
    .ctx_redirect_i           (dut_ctx_redirect),
    .ctx_cancel_i             (dut_ctx_cancel),
    .ctx_fault_i              (dut_ctx_fault),
    .decl_wr_valid_i          (dut_decl_wr_vld),
    .decl_wr_kind_i           (dut_decl_wr_kind),
    .decl_wr_chain_id_i       (dut_decl_wr_cid),
    .end_accept_i             (dut_end_accept),
    .e1_req_valid_i           (dut_e1_req_vld),
    .e1_head_op_seq_i         (dut_e1_head_seq),
    .e1_mode_snapshot_i       (dut_e1_mode_snap),
    .e1_grant_o               (dut_e1_grant),
    .e1_park_o                (dut_e1_park),
    .e1_allow_o               (dut_e1_allow),
    .e1_grant_inst_o          (dut_e1_grant_inst),
    .e1_grant_region_id_o     (dut_e1_grant_rid),
    .e2_accept_valid_i        (dut_e2_accept_vld),
    .e2_accept_count_i        (dut_e2_accept_cnt),
    .op_settle_valid_i        (dut_op_settle_vld),
    .op_settle_count_i        (dut_op_settle_cnt),
    .state_free_i             (dut_state_free),
    .region_done_req_i        (dut_rdone_req),
    .w6_region_done_valid_o   (dut_w6_rdone_vld),
    .w6_region_done_id_o      (dut_w6_rdone_id),
    .w6_region_done_gen_o     (dut_w6_rdone_gen),
    .w6_region_done_ack_i     (dut_w6_rdone_ack),
    .w6_fail_term_valid_o     (dut_w6_fail_vld),
    .w6_fail_term_id_o        (dut_w6_fail_id),
    .w6_fail_term_gen_o       (dut_w6_fail_gen),
    .w6_fail_term_code_o      (dut_w6_fail_code),
    .w6_fail_term_ack_i       (dut_w6_fail_ack),
    .region_busy_o            (dut_region_busy),
    .region_ended_o           (dut_region_ended),
    .wake_pulse_o             (dut_wake_pulse),
    .wake_inst_o              (dut_wake_inst),
    .wake_region_id_o         (dut_wake_rid),
    .obligations_closed_o     (dut_oblig_closed),
    .ctx_reusable_o           (dut_reusable),
    .reuse_blocked_o          (dut_reuse_blocked),
    .fault_valid_o            (dut_fault_vld),
    .fault_code_o             (dut_fault_code),
    .phase_o                  (dut_phase),
    .pending_valid_o          (dut_pending_vld),
    .pending_kind_o           (dut_pending_kind),
    .accepted_unsettled_o     (dut_unsettled),
    .ctx_region_id_o          (dut_ctx_rid),
    .state_free_seen_o        (dut_sfree_seen),
    .drain_record_active_o    (dut_drain_act),
    .drain_record_gen_o       (dut_drain_gen),
    .waiter_bitmap_o          (dut_waiter_bmap),
    .waiter_count_o           (dut_waiter_cnt),
    .waiter_req_tick_o        (dut_waiter_tick),
    .waiter_head_seq_o        (dut_waiter_seq),
    .waiter_mode_snap_o       (dut_waiter_snap),
    .waiter_gen_o             (dut_waiter_gen),
    .inst_busy_o              (dut_inst_busy),
    .inst_owner_o             (dut_inst_owner),
    .inst_owner_gen_o         (dut_inst_ogen),
    .inst_region_id_o         (dut_inst_rid),
    .inst_last_grant_o        (dut_inst_lgrant),
    .pmu_grant_cnt_o          (pmu_grant),
    .pmu_park_cnt_o           (pmu_park),
    .pmu_wake_cnt_o           (pmu_wake),
    .pmu_state_free_cnt_o     (pmu_sfree),
    .pmu_region_done_cnt_o    (pmu_rdone),
    .pmu_fail_term_cnt_o      (pmu_fail_term),
    .pmu_fault_cnt_o          (pmu_fault),
    .pmu_consume_cnt_o        (pmu_consume),
    .pmu_redirect_clear_cnt_o (pmu_rclr),
    .pmu_grant_settled_cnt_o  (pmu_gsettle)
  );

  // ---------------------------------------------------------------------------
  // Instance 3: REAL C033 W6 `event_table` (EV_KIND_REGION_DONE reliable store)
  // ---------------------------------------------------------------------------
  localparam word_t W3_PROD_ID = 64'h0000_0000_0000_0003;
  logic               ev_alloc_vld;
  event_key_t         ev_alloc_key;
  logic [1:0]         ev_alloc_kind;
  word_t              ev_alloc_prod, ev_alloc_fut;
  logic               ev_alloc_rdy, ev_alloc_rej;
  logic [2:0]         ev_comp_vld, ev_comp_rdy;
  completion_t [2:0]  ev_comp;
  event_key_t         ev_query_key;
  event_view_t        ev_query;

  // Optional TB holdoff (for Case 06 competing W6 bus traffic / Case 11 W6 ack holdoff)
  logic [CTX-1:0]     tb_w6_ack_holdoff;
  logic               tb_comp2_vld;
  completion_t        tb_comp2;

  always_comb begin
    for (int c = 0; c < CTX; c++) begin
      ev_comp[c] = '0;
      if (dut_w6_rdone_vld[c] && !tb_w6_ack_holdoff[c]) begin
        ev_comp_vld[c]                    = 1'b1;
        ev_comp[c].key.ctx.tile_id        = 64'd0;
        ev_comp[c].key.ctx.ctx_slot       = word_t'(c);
        ev_comp[c].key.ctx.ctx_generation = dut_w6_rdone_gen[c];
        ev_comp[c].key.local_event_id     = dut_w6_rdone_id[c];
        ev_comp[c].key.event_generation   = 64'd1;
        ev_comp[c].key.seq                = 64'd0;
        ev_comp[c].key.scope              = EV_SCOPE_TASK_PRIVATE;
        ev_comp[c].status                 = EV_DONE;
        ev_comp[c].producer_id            = W3_PROD_ID;
        ev_comp[c].error_code             = 64'd0;
      end else if (dut_w6_fail_vld[c] && !tb_w6_ack_holdoff[c]) begin
        ev_comp_vld[c]                    = 1'b1;
        ev_comp[c].key.ctx.tile_id        = 64'd0;
        ev_comp[c].key.ctx.ctx_slot       = word_t'(c);
        ev_comp[c].key.ctx.ctx_generation = dut_w6_fail_gen[c];
        ev_comp[c].key.local_event_id     = dut_w6_fail_id[c];
        ev_comp[c].key.event_generation   = 64'd1;
        ev_comp[c].key.seq                = 64'd0;
        ev_comp[c].key.scope              = EV_SCOPE_TASK_PRIVATE;
        ev_comp[c].status                 = EV_ERROR;
        ev_comp[c].producer_id            = W3_PROD_ID;
        ev_comp[c].error_code             = {59'd0, dut_w6_fail_code[c]};
      end else begin
        ev_comp_vld[c] = 1'b0;
      end
      dut_w6_rdone_ack[c] = dut_w6_rdone_vld[c] && !tb_w6_ack_holdoff[c] && ev_comp_rdy[c];
      dut_w6_fail_ack[c]  = dut_w6_fail_vld[c]  && !tb_w6_ack_holdoff[c] && ev_comp_rdy[c];
    end
    ev_comp_vld[2] = tb_comp2_vld;
    ev_comp[2]     = tb_comp2;
  end

  event_table #(
    .CONTEXT_COUNT(CTX),
    .FRONTIER     (8),
    .OPERANDS     (2),
    .SOURCES      (3),
    .COUNTER_BITS (16),
    .TILE_ID      (64'd0)
  ) u_ev (
    .clk_i           (clk),
    .rst_ni          (rstn),
    .alloc_valid_i   (ev_alloc_vld),
    .alloc_key_i     (ev_alloc_key),
    .alloc_kind_i    (ev_alloc_kind),
    .alloc_producer_i(ev_alloc_prod),
    .alloc_future_i  (ev_alloc_fut),
    .alloc_ready_o   (ev_alloc_rdy),
    .alloc_reject_o  (ev_alloc_rej),
    .comp_valid_i    (ev_comp_vld),
    .comp_i          (ev_comp),
    .comp_ready_o    (ev_comp_rdy),
    .wait_valid_i    (1'b0),
    .wait_all_i      (1'b0),
    .wait_ctx_i      ('0),
    .wait_count_i    ('0),
    .wait_keys_i     ('0),
    .wait_ready_o    (),
    .wait_reject_o   (),
    .direct_ok_o     (),
    .direct_fail_o   (),
    .park_o          (),
    .armed_o         (),
    .wake_ok_o       (),
    .wake_fail_o     (),
    .fault_valid_i   (1'b0),
    .fault_ctx_i     ('0),
    .query_key_i     (ev_query_key),
    .query_o         (ev_query),
    .counts_o        (),
    .counts_seen_o   (),
    .mark_events_i   (1'b0),
    .mark_count_o    (),
    .abandon_events_i(1'b0),
    .abandon_ready_o (),
    .live_events_o   ()
  );

  // ---------------------------------------------------------------------------
  // Instance 4: 3-Context N=1 instance (Case 05 strict old-FIFO ordering)
  // ---------------------------------------------------------------------------
  logic                c3_rstn;
  logic [2:0][63:0]    c3_gen, c3_hseq, c3_snap;
  logic [2:0]          c3_adv, c3_redir, c3_cancel, c3_fault;
  logic [2:0]          c3_dwr_vld, c3_end_acc, c3_e1_req, c3_e2_acc, c3_settle, c3_sfree, c3_rdreq;
  logic [2:0][2:0]     c3_dwr_kind, c3_e2_cnt, c3_set_cnt;
  logic [2:0][7:0]     c3_dwr_cid;
  logic [2:0]          c3_w6_rd_vld, c3_w6_rd_ack, c3_w6_fl_vld, c3_w6_fl_ack;
  logic [2:0]          c3_e1_grant, c3_e1_park, c3_e1_allow, c3_wake;
  logic [2:0][2:0]     c3_phase;
  logic [2:0]          c3_wbmap;
  logic [1:0]          c3_wcnt;
  logic [0:0]          c3_ibusy;
  logic [0:0][1:0]     c3_iowner;
  logic [31:0]         c3_pgrant, c3_ppark, c3_pwake, c3_prdone;

  vme_region_lease #(.CONTEXT_COUNT(3), .INSTANCES(1)) u_dut_c3 (
    .clk_i(clk), .rst_ni(c3_rstn),
    .ctx_gen_i(c3_gen), .ctx_advance_gen_i(c3_adv),
    .ctx_redirect_i(c3_redir), .ctx_cancel_i(c3_cancel), .ctx_fault_i(c3_fault),
    .decl_wr_valid_i(c3_dwr_vld), .decl_wr_kind_i(c3_dwr_kind), .decl_wr_chain_id_i(c3_dwr_cid),
    .end_accept_i(c3_end_acc),
    .e1_req_valid_i(c3_e1_req), .e1_head_op_seq_i(c3_hseq), .e1_mode_snapshot_i(c3_snap),
    .e1_grant_o(c3_e1_grant), .e1_park_o(c3_e1_park), .e1_allow_o(c3_e1_allow),
    .e1_grant_inst_o(), .e1_grant_region_id_o(),
    .e2_accept_valid_i(c3_e2_acc), .e2_accept_count_i(c3_e2_cnt),
    .op_settle_valid_i(c3_settle), .op_settle_count_i(c3_set_cnt),
    .state_free_i(c3_sfree), .region_done_req_i(c3_rdreq),
    .w6_region_done_valid_o(c3_w6_rd_vld), .w6_region_done_id_o(), .w6_region_done_gen_o(),
    .w6_region_done_ack_i(c3_w6_rd_ack),
    .w6_fail_term_valid_o(c3_w6_fl_vld), .w6_fail_term_id_o(), .w6_fail_term_gen_o(),
    .w6_fail_term_code_o(), .w6_fail_term_ack_i(c3_w6_fl_ack),
    .region_busy_o(), .region_ended_o(), .wake_pulse_o(c3_wake), .wake_inst_o(), .wake_region_id_o(),
    .obligations_closed_o(), .ctx_reusable_o(), .reuse_blocked_o(),
    .fault_valid_o(), .fault_code_o(), .phase_o(c3_phase),
    .pending_valid_o(), .pending_kind_o(), .accepted_unsettled_o(),
    .ctx_region_id_o(), .state_free_seen_o(), .drain_record_active_o(), .drain_record_gen_o(),
    .waiter_bitmap_o(c3_wbmap), .waiter_count_o(c3_wcnt),
    .waiter_req_tick_o(), .waiter_head_seq_o(), .waiter_mode_snap_o(), .waiter_gen_o(),
    .inst_busy_o(c3_ibusy), .inst_owner_o(c3_iowner), .inst_owner_gen_o(),
    .inst_region_id_o(), .inst_last_grant_o(),
    .pmu_grant_cnt_o(c3_pgrant), .pmu_park_cnt_o(c3_ppark), .pmu_wake_cnt_o(c3_pwake),
    .pmu_state_free_cnt_o(), .pmu_region_done_cnt_o(c3_prdone), .pmu_fail_term_cnt_o(),
    .pmu_fault_cnt_o(), .pmu_consume_cnt_o(), .pmu_redirect_clear_cnt_o(), .pmu_grant_settled_cnt_o()
  );

  // ---------------------------------------------------------------------------
  // Instance 5: 3-Context N=2 interface sanity instance (Case 13, D-29 note)
  // ---------------------------------------------------------------------------
  logic                n2_rstn;
  logic [2:0][63:0]    n2_gen, n2_hseq, n2_snap;
  logic [2:0]          n2_dwr_vld, n2_end_acc, n2_e1_req, n2_e2_acc, n2_settle, n2_sfree, n2_rdreq;
  logic [2:0][2:0]     n2_dwr_kind, n2_e2_cnt, n2_set_cnt;
  logic [2:0][7:0]     n2_dwr_cid;
  logic [2:0]          n2_w6_rd_vld, n2_w6_rd_ack;
  logic [2:0]          n2_e1_grant, n2_e1_park, n2_e1_allow, n2_wake;
  logic [2:0][0:0]     n2_e1_ginst, n2_winst;
  logic [2:0][2:0]     n2_phase;
  logic [2:0]          n2_wbmap;
  logic [1:0]          n2_ibusy;
  logic [1:0][1:0]     n2_iowner;

  vme_region_lease #(.CONTEXT_COUNT(3), .INSTANCES(2)) u_dut_n2 (
    .clk_i(clk), .rst_ni(n2_rstn),
    .ctx_gen_i(n2_gen), .ctx_advance_gen_i('0),
    .ctx_redirect_i('0), .ctx_cancel_i('0), .ctx_fault_i('0),
    .decl_wr_valid_i(n2_dwr_vld), .decl_wr_kind_i(n2_dwr_kind), .decl_wr_chain_id_i(n2_dwr_cid),
    .end_accept_i(n2_end_acc),
    .e1_req_valid_i(n2_e1_req), .e1_head_op_seq_i(n2_hseq), .e1_mode_snapshot_i(n2_snap),
    .e1_grant_o(n2_e1_grant), .e1_park_o(n2_e1_park), .e1_allow_o(n2_e1_allow),
    .e1_grant_inst_o(n2_e1_ginst), .e1_grant_region_id_o(),
    .e2_accept_valid_i(n2_e2_acc), .e2_accept_count_i(n2_e2_cnt),
    .op_settle_valid_i(n2_settle), .op_settle_count_i(n2_set_cnt),
    .state_free_i(n2_sfree), .region_done_req_i(n2_rdreq),
    .w6_region_done_valid_o(n2_w6_rd_vld), .w6_region_done_id_o(), .w6_region_done_gen_o(),
    .w6_region_done_ack_i(n2_w6_rd_ack),
    .w6_fail_term_valid_o(), .w6_fail_term_id_o(), .w6_fail_term_gen_o(),
    .w6_fail_term_code_o(), .w6_fail_term_ack_i('0),
    .region_busy_o(), .region_ended_o(), .wake_pulse_o(n2_wake), .wake_inst_o(n2_winst), .wake_region_id_o(),
    .obligations_closed_o(), .ctx_reusable_o(), .reuse_blocked_o(),
    .fault_valid_o(), .fault_code_o(), .phase_o(n2_phase),
    .pending_valid_o(), .pending_kind_o(), .accepted_unsettled_o(),
    .ctx_region_id_o(), .state_free_seen_o(), .drain_record_active_o(), .drain_record_gen_o(),
    .waiter_bitmap_o(n2_wbmap), .waiter_count_o(),
    .waiter_req_tick_o(), .waiter_head_seq_o(), .waiter_mode_snap_o(), .waiter_gen_o(),
    .inst_busy_o(n2_ibusy), .inst_owner_o(n2_iowner), .inst_owner_gen_o(),
    .inst_region_id_o(), .inst_last_grant_o(),
    .pmu_grant_cnt_o(), .pmu_park_cnt_o(), .pmu_wake_cnt_o(),
    .pmu_state_free_cnt_o(), .pmu_region_done_cnt_o(), .pmu_fail_term_cnt_o(),
    .pmu_fault_cnt_o(), .pmu_consume_cnt_o(), .pmu_redirect_clear_cnt_o(), .pmu_grant_settled_cnt_o()
  );

  // ---------------------------------------------------------------------------
  // Encoders for real RvvCore instructions (matching tb_rvv_cfg_flags.sv)
  // ---------------------------------------------------------------------------
  function automatic logic [24:0] enc_msetmtype();
    return {7'b1000010, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction

  function automatic logic [24:0] enc_vtzero(input logic [3:0] tile);
    return {6'b010000, 1'b1, 5'b11110, 5'd0, 3'b110, {tile, 1'b0}};
  endfunction

  function automatic logic [24:0] enc_vmv_v_x(input logic [4:0] vd);
    return {6'b010111, 1'b1, 5'd0, 5'd1, 3'b100, vd};
  endfunction

  // ---------------------------------------------------------------------------
  // Shared TB helpers
  // ---------------------------------------------------------------------------
  int rvv_parked_err_seen;
  int rvv_e2_accepted_while_parked;
  int rvv_tag_seq;

  always @(posedge clk) begin
    if (!rstn) begin
      rvv_parked_err_seen          <= 0;
      rvv_e2_accepted_while_parked <= 0;
    end else begin
      if (rvv_e2_parked_accept_err != '0) begin
        rvv_parked_err_seen <= rvv_parked_err_seen + 1;
      end
      for (int i = 0; i < NLANES; i++) begin
        int ac;
        ac = int'(rvv_e2_accept_ctx[i]);
        if (rvv_e2_accept_valid[i] && rvv_e2_accept_is_tile[i] &&
            (dut_waiter_bmap[ac] || dut_e1_park[ac])) begin
          rvv_e2_accepted_while_parked <= rvv_e2_accepted_while_parked + 1;
        end
      end
    end
  end

  task automatic clear_inputs();
    rvv_ctx_select      = '0;
    rvv_ctx_reset       = '0;
    rvv_vstart_upd_vld  = '0;
    rvv_vstart_upd_data = '0;
    rvv_vxrm            = '0;
    rvv_vxsat           = 1'b0;
    rvv_frm             = 3'd0;
    rvv_flush           = 1'b0;
    rvv_ctx_flush       = '0;
    rvv_ctx_cancel      = '0;
    rvv_inst_valid      = '0;
    rvv_inst_data       = '0;
    rvv_reg_read_valid  = '0;
    rvv_reg_read_data   = '0;
    rvv_freg_read_data  = '0;

    dut_ctx_adv_gen     = '0;
    dut_ctx_redirect    = '0;
    dut_ctx_cancel      = '0;
    dut_ctx_fault       = '0;
    dut_decl_wr_vld     = '0;
    dut_decl_wr_kind    = '0;
    dut_decl_wr_cid     = '0;
    dut_end_accept      = '0;
    dut_e1_req_vld      = '0;
    dut_e1_head_seq     = '0;
    tb_e2_override_vld  = '0;
    tb_e2_override_cnt  = '0;
    dut_op_settle_vld   = '0;
    dut_op_settle_cnt   = '0;
    dut_state_free      = '0;
    dut_rdone_req       = '0;

    ev_alloc_vld        = 1'b0;
    ev_alloc_key        = '0;
    ev_alloc_kind       = EV_KIND_REGION_DONE;
    ev_alloc_prod       = W3_PROD_ID;
    ev_alloc_fut        = 64'd1;
    ev_query_key        = '0;
    tb_w6_ack_holdoff   = '0;
    tb_comp2_vld        = 1'b0;
    tb_comp2            = '0;
  endtask

  task automatic reset_all();
    clear_inputs();
    dut_ctx_gen[0] = 64'd1;
    dut_ctx_gen[1] = 64'd1;
    rvv_ctx_gen[0] = 16'd1;
    rvv_ctx_gen[1] = 16'd1;
    rvv_tag_seq    = 1;
    rstn           = 1'b0;
    repeat (3) @(posedge clk);
    #1;
    rstn = 1'b1;
    @(posedge clk);
    #1;
  endtask

  task automatic step();
    @(posedge clk);
    #1;
  endtask

  // Issue one real msetmtype into RvvCore for Context `c` so ctx_config_state_o[c]
  // has a real settled BF16-MAC / FP32-MAC mode snapshot before E1!
  task automatic setup_rvv_mtype(input int c, input logic [31:0] mtype_val, input logic [31:0] vtype_val);
    logic [`ROB_TAG_WIDTH-1:0] tag;
    tag = {48'd0, rvv_tag_seq[14:0], c[0]};
    rvv_tag_seq = rvv_tag_seq + 1;
    rvv_inst_valid[0]        = 1'b1;
    rvv_inst_data[0].rob_tag = tag;
    rvv_inst_data[0].pc      = 32'h0000_1000 + (c * 32'h100);
    rvv_inst_data[0].opcode  = RVV;
    rvv_inst_data[0].bits    = enc_msetmtype();
    step();
    rvv_inst_valid[0]        = 1'b0;
    // Register file operands arrive 1 cycle after inst accept (RvvFrontEnd protocol)
    rvv_reg_read_valid[0]    = 1'b1;
    rvv_reg_read_data[0]     = mtype_val;
    rvv_reg_read_valid[1]    = 1'b1;
    rvv_reg_read_data[1]     = vtype_val;
    step();
    rvv_reg_read_valid       = '0;
    rvv_reg_read_data        = '0;
    step();
  endtask

  // Allocate a W6 EV_KIND_REGION_DONE event in real event_table for (ctx, gen, region_id)
  task automatic alloc_w6_region_event(input int c, input word_t gen, input word_t rid);
    ev_alloc_vld                     = 1'b1;
    ev_alloc_key.ctx.tile_id         = 64'd0;
    ev_alloc_key.ctx.ctx_slot        = word_t'(c);
    ev_alloc_key.ctx.ctx_generation  = gen;
    ev_alloc_key.local_event_id      = rid;
    ev_alloc_key.event_generation    = 64'd1;
    ev_alloc_key.seq                 = 64'd0;
    ev_alloc_key.scope               = EV_SCOPE_TASK_PRIVATE;
    ev_alloc_kind                    = EV_KIND_REGION_DONE;
    ev_alloc_prod                    = W3_PROD_ID;
    ev_alloc_fut                     = 64'd1;
    step();
    ev_alloc_vld                     = 1'b0;
  endtask

  task automatic query_w6_event(input int c, input word_t gen, input word_t rid, output event_view_t view);
    ev_query_key.ctx.tile_id         = 64'd0;
    ev_query_key.ctx.ctx_slot        = word_t'(c);
    ev_query_key.ctx.ctx_generation  = gen;
    ev_query_key.local_event_id      = rid;
    ev_query_key.event_generation    = 64'd1;
    ev_query_key.seq                 = 64'd0;
    ev_query_key.scope               = EV_SCOPE_TASK_PRIVATE;
    #1;
    view = ev_query;
  endtask

  task automatic do_csrw(input int c, input logic [2:0] kind, input logic [7:0] cid);
    dut_decl_wr_vld[c]  = 1'b1;
    dut_decl_wr_kind[c] = kind;
    dut_decl_wr_cid[c]  = cid;
    step();
    dut_decl_wr_vld[c]  = 1'b0;
  endtask

  // Present real vtzero at W2 dispatch E1 gate: forwards to RvvCore ONLY if dut_e1_allow[c] == 1!
  task automatic present_e1_and_maybe_dispatch(
    input int c,
    input logic [63:0] hseq,
    input logic [3:0] tile,
    input bit allow_rvv_forward,
    output bit granted_comb,
    output bit parked_comb,
    output bit allowed_comb,
    output bit rvv_e2_fired,
    output word_t grant_rid
  );
    logic [`ROB_TAG_WIDTH-1:0] tag;
    tag = {48'd0, rvv_tag_seq[14:0], c[0]};
    rvv_tag_seq = rvv_tag_seq + 1;

    dut_e1_req_vld[c]  = 1'b1;
    dut_e1_head_seq[c] = hseq;
    #1;
    granted_comb = dut_e1_grant[c];
    parked_comb  = dut_e1_park[c];
    allowed_comb = dut_e1_allow[c];
    grant_rid    = dut_e1_grant_rid[c];

    if (allow_rvv_forward && dut_e1_allow[c]) begin
      rvv_inst_valid[0]        = 1'b1;
      rvv_inst_data[0].rob_tag = tag;
      rvv_inst_data[0].pc      = 32'h0000_2000 + (c * 32'h100);
      rvv_inst_data[0].opcode  = RVV;
      rvv_inst_data[0].bits    = enc_vtzero(tile);
      #1;
      rvv_e2_fired = rvv_e2_accept_valid[0] && rvv_e2_accept_is_tile[0] &&
                     (int'(rvv_e2_accept_ctx[0]) == c);
    end else begin
      rvv_inst_valid[0] = 1'b0;
      rvv_e2_fired      = 1'b0;
    end
    step();
    dut_e1_req_vld[c] = 1'b0;
    rvv_inst_valid[0] = 1'b0;
  endtask

  // Issue real vtzero directly to RvvCore after wake (E2 consume on already-GRANTED ctx)
  task automatic dispatch_granted_to_rvv(input int c, input logic [3:0] tile, output bit fired);
    logic [`ROB_TAG_WIDTH-1:0] tag;
    tag = {48'd0, rvv_tag_seq[14:0], c[0]};
    rvv_tag_seq = rvv_tag_seq + 1;
    rvv_inst_valid[0]        = 1'b1;
    rvv_inst_data[0].rob_tag = tag;
    rvv_inst_data[0].pc      = 32'h0000_2400 + (c * 32'h100);
    rvv_inst_data[0].opcode  = RVV;
    rvv_inst_data[0].bits    = enc_vtzero(tile);
    #1;
    fired = rvv_e2_accept_valid[0] && rvv_e2_accept_is_tile[0] &&
            (int'(rvv_e2_accept_ctx[0]) == c);
    step();
    rvv_inst_valid[0] = 1'b0;
  endtask

  // Issue non-tile RVV op (vmv.v.x) for Context c to verify zero HOL in RvvCore
  task automatic issue_non_tile_rvv(input int c, output bit fired);
    logic [`ROB_TAG_WIDTH-1:0] tag;
    tag = {48'd0, rvv_tag_seq[14:0], c[0]};
    rvv_tag_seq = rvv_tag_seq + 1;
    rvv_inst_valid[0]        = 1'b1;
    rvv_inst_data[0].rob_tag = tag;
    rvv_inst_data[0].pc      = 32'h0000_3000 + (c * 32'h100);
    rvv_inst_data[0].opcode  = RVV;
    rvv_inst_data[0].bits    = enc_vmv_v_x(5'd2);
    #1;
    fired = rvv_e2_accept_valid[0] && !rvv_e2_accept_is_tile[0];
    step();
    rvv_inst_valid[0] = 1'b0;
  endtask

  // ---------------------------------------------------------------------------
  // Case storage for JSON emission
  // ---------------------------------------------------------------------------
  string json_entries [13];
  bit    case_pass    [13];

  initial begin
    bit ok;
    bit g, pk, al, e2f, nt_f;
    word_t rid0, rid1;
    event_view_t ev0, ev1;
    logic [63:0] snap_exp;
    int cyc;
    bit woke;

    // Default init for secondary instances
    c3_rstn = 1'b0; c3_gen = '0; c3_hseq = '0; c3_snap = '0;
    c3_adv = '0; c3_redir = '0; c3_cancel = '0; c3_fault = '0;
    c3_dwr_vld = '0; c3_dwr_kind = '0; c3_dwr_cid = '0;
    c3_end_acc = '0; c3_e1_req = '0; c3_e2_acc = '0; c3_e2_cnt = '0;
    c3_settle = '0; c3_set_cnt = '0; c3_sfree = '0; c3_rdreq = '0;
    c3_w6_rd_ack = '0; c3_w6_fl_ack = '0;

    n2_rstn = 1'b0; n2_gen = '0; n2_hseq = '0; n2_snap = '0;
    n2_dwr_vld = '0; n2_dwr_kind = '0; n2_dwr_cid = '0;
    n2_end_acc = '0; n2_e1_req = '0; n2_e2_acc = '0; n2_e2_cnt = '0;
    n2_settle = '0; n2_set_cnt = '0; n2_sfree = '0; n2_rdreq = '0;
    n2_w6_rd_ack = '0;

    // =========================================================================
    // CASE 01: Normal single grant -> E2 consume -> settle -> END -> state_free -> W6 region_done
    // =========================================================================
    begin
      bit u1_no_early_bind, u2_no_early_consume, sfree_no_release, ev_done_ok;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);

      // U1: csrw REGION_START must NOT bind instance or create waiter
      do_csrw(0, DECL_REGION_START, 8'd0);
      u1_no_early_bind = (dut_inst_busy == 1'b0) && (dut_waiter_bmap == 2'b00) &&
                         dut_pending_vld[0] && (dut_phase[0] == PHASE_IDLE);

      // E1 grant WITHOUT E2 accept yet -> U2: pending stays ARMED!
      present_e1_and_maybe_dispatch(0, 64'd10, 4'd0, 1'b0, g, pk, al, e2f, rid0);
      u2_no_early_consume = g && al && !pk && dut_inst_busy[0] && (dut_inst_owner[0] == 1'b0) &&
                            dut_pending_vld[0] && (dut_phase[0] == PHASE_GRANTED);

      // Allocate W6 EV_KIND_REGION_DONE record for rid0
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);

      // E2 accept via real RvvCore -> pending consumed atomically ONCE!
      dispatch_granted_to_rvv(0, 4'd0, e2f);
      ok = u1_no_early_bind && u2_no_early_consume && e2f &&
           !dut_pending_vld[0] && (dut_phase[0] == PHASE_ACTIVE) &&
           (dut_unsettled[0] == 7'd1) && (pmu_consume == 32'd1);

      // Settle accepted op, then END -> state_free (must NOT release!)
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      do_csrw(0, DECL_REGION_END, 8'd0);
      dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
      dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;
      sfree_no_release = dut_sfree_seen[0] && dut_inst_busy[0] && (dut_phase[0] == PHASE_END_DRAIN);

      // region_done -> W6 event_table ack -> PHASE_REGION_DONE + inst released
      dut_rdone_req[0] = 1'b1; step(); dut_rdone_req[0] = 1'b0;
      step(); // W6 completion_bus ack beat
      query_w6_event(0, dut_ctx_gen[0], rid0, ev0);
      ev_done_ok = ev0.live && (ev0.kind == EV_KIND_REGION_DONE) && (ev0.status == EV_DONE);

      ok = ok && sfree_no_release && ev_done_ok &&
           (dut_phase[0] == PHASE_REGION_DONE) && !dut_inst_busy[0] &&
           dut_oblig_closed[0] && dut_reusable[0] && (dut_waiter_bmap == 2'b00) &&
           (pmu_grant == 32'd1) && (pmu_park == 32'd0) && (pmu_sfree == 32'd1) &&
           (pmu_rdone == 32'd1) && (pmu_fault == 32'd0);

      case_pass[0] = ok;
      json_entries[0] = $sformatf(
        "\"01_normal_single_grant_done\":{\"pass\":%s,\"n_scope\":\"N>=1\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"u1_no_early_bind\":%s,\"u2_no_early_consume\":%s,\"sfree_no_release\":%s,\"pmu\":{\"grant\":%0d,\"park\":%0d,\"wake\":%0d,\"state_free\":%0d,\"region_done\":%0d,\"fail_term\":%0d,\"consume\":%0d}}",
        ok?"true":"false", 2'b00, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), u1_no_early_bind?"true":"false", u2_no_early_consume?"true":"false",
        sfree_no_release?"true":"false", pmu_grant, pmu_park, pmu_wake, pmu_sfree, pmu_rdone, pmu_fail_term, pmu_consume
      );
    end

    // =========================================================================
    // CASE 02: Normal stall keeps pending ARMED (U2/U4) + idempotent E1 + single E2 consume
    // =========================================================================
    begin
      bit stall_ok;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      do_csrw(0, DECL_REGION_START, 8'd0);

      // E1 grant on beat 0, then stall for 4 cycles re-presenting E1 (simulating RvvFrontEnd full)
      present_e1_and_maybe_dispatch(0, 64'd20, 4'd0, 1'b0, g, pk, al, e2f, rid0);
      stall_ok = g && al && dut_pending_vld[0] && (dut_phase[0] == PHASE_GRANTED);
      for (int s = 0; s < 4; s++) begin
        bit gs, pks, als, e2s;
        word_t rids;
        present_e1_and_maybe_dispatch(0, 64'd20, 4'd0, 1'b0, gs, pks, als, e2s, rids);
        stall_ok = stall_ok && gs && als && !pks && (rids == rid0) &&
                   dut_pending_vld[0] && (dut_phase[0] == PHASE_GRANTED) &&
                   (pmu_grant == 32'd1) && (dut_waiter_bmap == 2'b00);
      end

      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);
      // Now RvvFrontEnd accepts (E2) -> consumes pending ONCE
      dispatch_granted_to_rvv(0, 4'd0, e2f);
      // Issue a second tile op inside ACTIVE (no pending needed -> accepted_unsettled == 2)
      dispatch_granted_to_rvv(0, 4'd1, nt_f);

      ok = stall_ok && e2f && nt_f && !dut_pending_vld[0] &&
           (dut_phase[0] == PHASE_ACTIVE) && (dut_unsettled[0] == 7'd2) && (pmu_consume == 32'd1);

      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd2; step();
      dut_op_settle_vld[0] = 1'b0;
      do_csrw(0, DECL_REGION_END, 8'd0);
      dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
      dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;
      dut_rdone_req[0]  = 1'b1; step(); dut_rdone_req[0]  = 1'b0;
      step();
      query_w6_event(0, dut_ctx_gen[0], rid0, ev0);

      ok = ok && (dut_phase[0] == PHASE_REGION_DONE) && !dut_inst_busy[0] &&
           (ev0.status == EV_DONE) && (pmu_grant == 32'd1) && (pmu_rdone == 32'd1);
      case_pass[1] = ok;
      json_entries[1] = $sformatf(
        "\"02_normal_stall_keeps_pending\":{\"pass\":%s,\"n_scope\":\"N>=1\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"stall_ok\":%s,\"pmu\":{\"grant\":%0d,\"park\":%0d,\"wake\":%0d,\"consume\":%0d,\"region_done\":%0d}}",
        ok?"true":"false", 2'b00, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), stall_ok?"true":"false", pmu_grant, pmu_park, pmu_wake, pmu_consume, pmu_rdone
      );
    end

    // =========================================================================
    // CASE 03: Contention E1 pre-queue park + zero HOL + U6 event-driven wake (N=1)
    // Kills Mutant #1 (waiter-on-accepted) and Mutant #4 (queue-before-park)!
    // =========================================================================
    begin
      logic [1:0] peak_wb;
      bit park_ok, idem_ok, no_hol_ok, snap_ok, sfree_still_parked, wake_ok;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      setup_rvv_mtype(1, (32'd16 << 10) | (32'd2 << 5) | 32'd2, 32'h0000_01C9);
      snap_exp = pack_mode_snapshot(rvv_ctx_cfg_state[1]);

      // Ctx0 acquires instance 0 and enters ACTIVE
      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd30, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);
      ok = g && al && e2f && (dut_phase[0] == PHASE_ACTIVE);

      // Ctx1 arms REGION_START and presents E1 -> MUST park pre-queue without E2 accept!
      do_csrw(1, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(1, 64'd77, 4'd2, 1'b1, g, pk, al, e2f, rid1);
      peak_wb = dut_waiter_bmap;
      park_ok = !g && pk && !al && !e2f && (dut_waiter_bmap == 2'b10) && (dut_waiter_cnt == 2'd1) &&
                dut_region_busy[1] && dut_pending_vld[1] && (dut_phase[1] == PHASE_PARKED);
      snap_ok = (dut_waiter_seq[1] == 64'd77) && (dut_waiter_snap[1] == snap_exp) &&
                (dut_waiter_gen[1] == dut_ctx_gen[1]);

      // Re-presenting E1 on parked Ctx1 is idempotent (no duplicate waiter)
      present_e1_and_maybe_dispatch(1, 64'd77, 4'd2, 1'b1, g, pk, al, e2f, rid1);
      idem_ok = !g && pk && !al && (dut_waiter_cnt == 2'd1) && (pmu_park == 32'd1);

      // Ctx0 continues executing non-tile RVV ops unhindered (zero HOL!)
      issue_non_tile_rvv(0, nt_f);
      no_hol_ok = nt_f && (rvv_parked_err_seen == 0) && (rvv_e2_accepted_while_parked == 0);

      // Ctx0 settles, END, state_free -> Ctx1 MUST STILL be parked!
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      do_csrw(0, DECL_REGION_END, 8'd0);
      dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
      dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;
      sfree_still_parked = (dut_waiter_bmap == 2'b10) && dut_inst_busy[0] &&
                           (dut_inst_owner[0] == 1'b0) && (dut_wake_pulse == 2'b00);

      // Ctx0 region_done -> W6 ack -> event-driven wake of Ctx1 WITHOUT polling e1_req!
      dut_rdone_req[0] = 1'b1; step(); dut_rdone_req[0] = 1'b0;
      woke = 1'b0;
      for (cyc = 0; cyc < 8; cyc++) begin
        step();
        if (dut_wake_pulse[1]) begin
          woke = 1'b1;
          rid1 = dut_wake_rid[1];
          break;
        end
      end
      wake_ok = woke && (dut_phase[1] == PHASE_GRANTED) && !dut_region_busy[1] &&
                (dut_waiter_bmap == 2'b00) && dut_inst_busy[0] && (dut_inst_owner[0] == 1'b1);

      // Ctx1 completes its region cleanly
      if (wake_ok) begin
        alloc_w6_region_event(1, dut_ctx_gen[1], rid1);
        dispatch_granted_to_rvv(1, 4'd2, e2f);
        dut_op_settle_vld[1] = 1'b1; dut_op_settle_cnt[1] = 3'd1; step();
        dut_op_settle_vld[1] = 1'b0;
        do_csrw(1, DECL_REGION_END, 8'd0);
        dut_end_accept[1] = 1'b1; step(); dut_end_accept[1] = 1'b0;
        dut_state_free[1] = 1'b1; step(); dut_state_free[1] = 1'b0;
        dut_rdone_req[1]  = 1'b1; step(); dut_rdone_req[1]  = 1'b0;
        step();
      end
      query_w6_event(0, dut_ctx_gen[0], rid0, ev0);
      query_w6_event(1, dut_ctx_gen[1], rid1, ev1);

      ok = ok && park_ok && snap_ok && idem_ok && no_hol_ok && sfree_still_parked && wake_ok &&
           (dut_phase[0] == PHASE_REGION_DONE) && (dut_phase[1] == PHASE_REGION_DONE) &&
           (ev0.status == EV_DONE) && (ev1.status == EV_DONE) &&
           (dut_waiter_bmap == 2'b00) && !dut_inst_busy[0] &&
           (pmu_grant == 32'd2) && (pmu_park == 32'd1) && (pmu_wake == 32'd1) && (pmu_rdone == 32'd2);
      case_pass[2] = ok;
      json_entries[2] = $sformatf(
        "\"03_contention_e1_park_wake_fifo\":{\"pass\":%s,\"n_scope\":\"N=1_only\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"w6_ev_ctx1\":\"%s\",\"park_ok\":%s,\"snap_ok\":%s,\"no_hol_ok\":%s,\"sfree_still_parked\":%s,\"wake_ok\":%s,\"rvv_parked_err\":%0d,\"rvv_e2_while_parked\":%0d,\"pmu\":{\"grant\":%0d,\"park\":%0d,\"wake\":%0d,\"region_done\":%0d}}",
        ok?"true":"false", peak_wb, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), ev_status_str(ev1.status),
        park_ok?"true":"false", snap_ok?"true":"false", no_hol_ok?"true":"false",
        sfree_still_parked?"true":"false", wake_ok?"true":"false",
        rvv_parked_err_seen, rvv_e2_accepted_while_parked, pmu_grant, pmu_park, pmu_wake, pmu_rdone
      );
    end

    // =========================================================================
    // CASE 04: Same-cycle release + fresh E1 request (release-before-grant / wake_coalesce, N=1)
    // =========================================================================
    begin
      logic [1:0] peak_wb;
      bit no_double_grant, woke_next;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      setup_rvv_mtype(1, (32'd16 << 10) | (32'd2 << 5) | 32'd2, 32'h0000_01C9);

      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd40, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      do_csrw(0, DECL_REGION_END, 8'd0);
      dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
      dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;

      // Arm Ctx1 REGION_START before Ctx0 region_done ack beat
      do_csrw(1, DECL_REGION_START, 8'd0);
      // Latch Ctx0 region_done_req -> next cycle w6_region_done_valid_o[0]==1 & W6 acks!
      dut_rdone_req[0] = 1'b1; step(); dut_rdone_req[0] = 1'b0;

      // On THIS exact W6 ack cycle for Ctx0, simultaneously present Ctx1 E1 request!
      dut_e1_req_vld[1]  = 1'b1;
      dut_e1_head_seq[1] = 64'd41;
      #1;
      // Release-before-grant: Ctx1 MUST NOT double-grant on release beat; parks into waiter FIFO!
      no_double_grant = dut_w6_rdone_ack[0] && !dut_e1_grant[1] && dut_e1_park[1] && !dut_e1_allow[1];
      step();
      dut_e1_req_vld[1] = 1'b0;
      peak_wb = dut_waiter_bmap;
      // After release beat: inst is free (0), Ctx0 is REGION_DONE, Ctx1 is PARKED (waiter_bitmap=2'b10)
      no_double_grant = no_double_grant && !dut_inst_busy[0] && (dut_phase[0] == PHASE_REGION_DONE) &&
                        (dut_waiter_bmap == 2'b10);

      // Next beat: wake_select automatically grants freed instance to Ctx1!
      step();
      woke_next = dut_wake_pulse[1] && (dut_phase[1] == PHASE_GRANTED) &&
                  (dut_waiter_bmap == 2'b00) && dut_inst_busy[0] && (dut_inst_owner[0] == 1'b1);
      rid1 = dut_wake_rid[1];

      if (woke_next) begin
        alloc_w6_region_event(1, dut_ctx_gen[1], rid1);
        dispatch_granted_to_rvv(1, 4'd1, e2f);
        dut_op_settle_vld[1] = 1'b1; dut_op_settle_cnt[1] = 3'd1; step();
        dut_op_settle_vld[1] = 1'b0;
        do_csrw(1, DECL_REGION_END, 8'd0);
        dut_end_accept[1] = 1'b1; step(); dut_end_accept[1] = 1'b0;
        dut_state_free[1] = 1'b1; step(); dut_state_free[1] = 1'b0;
        dut_rdone_req[1]  = 1'b1; step(); dut_rdone_req[1]  = 1'b0;
        step();
      end
      query_w6_event(0, dut_ctx_gen[0], rid0, ev0);
      query_w6_event(1, dut_ctx_gen[1], rid1, ev1);

      ok = no_double_grant && woke_next && (dut_phase[0] == PHASE_REGION_DONE) &&
           (dut_phase[1] == PHASE_REGION_DONE) && !dut_inst_busy[0] &&
           (ev0.status == EV_DONE) && (ev1.status == EV_DONE) &&
           (pmu_grant == 32'd2) && (pmu_wake == 32'd1) && (pmu_rdone == 32'd2);
      case_pass[3] = ok;
      json_entries[3] = $sformatf(
        "\"04_contention_same_cycle_release_req\":{\"pass\":%s,\"n_scope\":\"N=1_only\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"w6_ev_ctx1\":\"%s\",\"no_double_grant\":%s,\"woke_next\":%s,\"pmu\":{\"grant\":%0d,\"park\":%0d,\"wake\":%0d,\"region_done\":%0d}}",
        ok?"true":"false", peak_wb, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), ev_status_str(ev1.status),
        no_double_grant?"true":"false", woke_next?"true":"false", pmu_grant, pmu_park, pmu_wake, pmu_rdone
      );
    end

    // =========================================================================
    // CASE 05: Strict old-FIFO fairness across 3 Contexts (Ctx2 arrives before Ctx1 -> Ctx2 wakes first! N=1)
    // =========================================================================
    begin
      logic [2:0] peak_wb3;
      bit ctx2_first_ok, ctx1_second_ok;
      c3_rstn = 1'b0;
      c3_gen[0] = 64'd1; c3_gen[1] = 64'd1; c3_gen[2] = 64'd1;
      repeat (2) step();
      c3_rstn = 1'b1; step();

      // Ctx0 acquires instance 0
      c3_dwr_vld[0] = 1'b1; c3_dwr_kind[0] = DECL_REGION_START; step(); c3_dwr_vld[0] = 1'b0;
      c3_e1_req[0]  = 1'b1; c3_e2_acc[0] = 1'b1; c3_e2_cnt[0] = 3'd1; step();
      c3_e1_req[0]  = 1'b0; c3_e2_acc[0] = 1'b0;

      // Ctx2 arrives FIRST -> parks (waiter_bitmap = 3'b100)
      c3_dwr_vld[2] = 1'b1; c3_dwr_kind[2] = DECL_REGION_START; step(); c3_dwr_vld[2] = 1'b0;
      c3_e1_req[2]  = 1'b1; c3_hseq[2] = 64'd201; step(); c3_e1_req[2] = 1'b0;

      // Ctx1 arrives SECOND -> parks behind Ctx2 (waiter_bitmap = 3'b110)
      c3_dwr_vld[1] = 1'b1; c3_dwr_kind[1] = DECL_REGION_START; step(); c3_dwr_vld[1] = 1'b0;
      c3_e1_req[1]  = 1'b1; c3_hseq[1] = 64'd102; step(); c3_e1_req[1] = 1'b0;
      peak_wb3 = c3_wbmap;

      // Ctx0 finishes -> W6 ack -> Ctx2 (older!) MUST wake FIRST, Ctx1 stays parked!
      c3_settle[0] = 1'b1; c3_set_cnt[0] = 3'd1; step(); c3_settle[0] = 1'b0;
      c3_end_acc[0] = 1'b1; step(); c3_end_acc[0] = 1'b0;
      c3_sfree[0]   = 1'b1; step(); c3_sfree[0]   = 1'b0;
      c3_rdreq[0]   = 1'b1; step(); c3_rdreq[0]   = 1'b0;
      c3_w6_rd_ack[0] = 1'b1; step(); c3_w6_rd_ack[0] = 1'b0;
      step(); // wake beat
      ctx2_first_ok = (peak_wb3 == 3'b110) && (c3_wake == 3'b100) && (c3_wbmap == 3'b010) &&
                      c3_ibusy[0] && (c3_iowner[0] == 2'd2) && (c3_phase[2] == PHASE_GRANTED);

      // Ctx2 completes -> Ctx1 wakes SECOND!
      c3_e2_acc[2] = 1'b1; c3_e2_cnt[2] = 3'd1; step(); c3_e2_acc[2] = 1'b0;
      c3_settle[2] = 1'b1; c3_set_cnt[2] = 3'd1; step(); c3_settle[2] = 1'b0;
      c3_end_acc[2] = 1'b1; step(); c3_end_acc[2] = 1'b0;
      c3_sfree[2]   = 1'b1; step(); c3_sfree[2]   = 1'b0;
      c3_rdreq[2]   = 1'b1; step(); c3_rdreq[2]   = 1'b0;
      c3_w6_rd_ack[2] = 1'b1; step(); c3_w6_rd_ack[2] = 1'b0;
      step();
      ctx1_second_ok = (c3_wake == 3'b010) && (c3_wbmap == 3'b000) &&
                       c3_ibusy[0] && (c3_iowner[0] == 2'd1) && (c3_phase[1] == PHASE_GRANTED);

      // Ctx1 completes
      c3_e2_acc[1] = 1'b1; c3_e2_cnt[1] = 3'd1; step(); c3_e2_acc[1] = 1'b0;
      c3_settle[1] = 1'b1; c3_set_cnt[1] = 3'd1; step(); c3_settle[1] = 1'b0;
      c3_end_acc[1] = 1'b1; step(); c3_end_acc[1] = 1'b0;
      c3_sfree[1]   = 1'b1; step(); c3_sfree[1]   = 1'b0;
      c3_rdreq[1]   = 1'b1; step(); c3_rdreq[1]   = 1'b0;
      c3_w6_rd_ack[1] = 1'b1; step(); c3_w6_rd_ack[1] = 1'b0;

      ok = ctx2_first_ok && ctx1_second_ok &&
           (c3_phase[0] == PHASE_REGION_DONE) && (c3_phase[1] == PHASE_REGION_DONE) &&
           (c3_phase[2] == PHASE_REGION_DONE) && !c3_ibusy[0] && (c3_wbmap == 3'b000) &&
           (c3_pgrant == 32'd3) && (c3_ppark == 32'd2) && (c3_pwake == 32'd2) && (c3_prdone == 32'd3);
      case_pass[4] = ok;
      json_entries[4] = $sformatf(
        "\"05_contention_fifo_ordering_c3\":{\"pass\":%s,\"n_scope\":\"N=1_only\",\"waiter_bitmap_peak\":\"%03b\",\"waiter_bitmap_final\":\"%03b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"terminal_ctx2\":\"%s\",\"ctx2_first_ok\":%s,\"ctx1_second_ok\":%s,\"pmu\":{\"grant\":%0d,\"park\":%0d,\"wake\":%0d,\"region_done\":%0d}}",
        ok?"true":"false", peak_wb3, c3_wbmap,
        phase_to_terminal(c3_phase[0]), phase_to_terminal(c3_phase[1]), phase_to_terminal(c3_phase[2]),
        ctx2_first_ok?"true":"false", ctx1_second_ok?"true":"false", c3_pgrant, c3_ppark, c3_pwake, c3_prdone
      );
    end

    // =========================================================================
    // CASE 06: W6 ack backpressure holds instance until W6 event_table reliably stores EV_DONE (N=1)
    // =========================================================================
    begin
      logic [1:0] peak_wb;
      bit held_during_bp, wake_after_w6_ack;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      setup_rvv_mtype(1, (32'd16 << 10) | (32'd2 << 5) | 32'd2, 32'h0000_01C9);

      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd60, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);

      do_csrw(1, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(1, 64'd61, 4'd1, 1'b1, g, pk, al, e2f, rid1);
      peak_wb = dut_waiter_bmap;

      // Ctx0 finishes state_free and requests region_done while W6 ack is held off for 3 cycles
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      do_csrw(0, DECL_REGION_END, 8'd0);
      dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
      dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;

      tb_w6_ack_holdoff[0] = 1'b1;
      dut_rdone_req[0]     = 1'b1; step(); dut_rdone_req[0] = 1'b0;

      held_during_bp = 1'b1;
      for (int k = 0; k < 3; k++) begin
        step();
        held_during_bp = held_during_bp && dut_w6_rdone_vld[0] && dut_inst_busy[0] &&
                         (dut_inst_owner[0] == 1'b0) && (dut_waiter_bmap == 2'b10) &&
                         (dut_wake_pulse == 2'b00);
      end

      // Release W6 ack (real event_table accepts EV_DONE without software WAIT!)
      tb_w6_ack_holdoff[0] = 1'b0;
      step(); // W6 ack beat
      step(); // wake beat
      wake_after_w6_ack = dut_wake_pulse[1] && (dut_phase[1] == PHASE_GRANTED) &&
                          (dut_waiter_bmap == 2'b00) && (dut_inst_owner[0] == 1'b1);
      rid1 = dut_wake_rid[1];

      if (wake_after_w6_ack) begin
        alloc_w6_region_event(1, dut_ctx_gen[1], rid1);
        dispatch_granted_to_rvv(1, 4'd1, e2f);
        dut_op_settle_vld[1] = 1'b1; dut_op_settle_cnt[1] = 3'd1; step();
        dut_op_settle_vld[1] = 1'b0;
        do_csrw(1, DECL_REGION_END, 8'd0);
        dut_end_accept[1] = 1'b1; step(); dut_end_accept[1] = 1'b0;
        dut_state_free[1] = 1'b1; step(); dut_state_free[1] = 1'b0;
        dut_rdone_req[1]  = 1'b1; step(); dut_rdone_req[1]  = 1'b0;
        step();
      end
      query_w6_event(0, dut_ctx_gen[0], rid0, ev0);
      query_w6_event(1, dut_ctx_gen[1], rid1, ev1);

      ok = held_during_bp && wake_after_w6_ack &&
           (dut_phase[0] == PHASE_REGION_DONE) && (dut_phase[1] == PHASE_REGION_DONE) &&
           (ev0.status == EV_DONE) && (ev1.status == EV_DONE) && !dut_inst_busy[0];
      case_pass[5] = ok;
      json_entries[5] = $sformatf(
        "\"06_contention_w6_backpressure\":{\"pass\":%s,\"n_scope\":\"N=1_only\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"w6_ev_ctx1\":\"%s\",\"held_during_bp\":%s,\"wake_after_w6_ack\":%s,\"pmu\":{\"grant\":%0d,\"park\":%0d,\"wake\":%0d,\"region_done\":%0d}}",
        ok?"true":"false", peak_wb, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), ev_status_str(ev1.status),
        held_during_bp?"true":"false", wake_after_w6_ack?"true":"false", pmu_grant, pmu_park, pmu_wake, pmu_rdone
      );
    end

    // =========================================================================
    // CASE 07: Conflict — A1 ARMED_CONFLICT, F2 NESTED_START, F1 TOUCH_WITHOUT_BINDING
    // =========================================================================
    begin
      bit armed_flt_ok, nested_flt_ok, f1_flt_ok;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);

      // (a) A1 ARMED_CONFLICT: second csrw while ARMED
      do_csrw(0, DECL_REGION_START, 8'd0);
      do_csrw(0, DECL_REGION_START, 8'd0);
      armed_flt_ok = dut_fault_vld[0] && (dut_fault_code[0] == FLT_ARMED_CONFLICT) &&
                     (dut_phase[0] == PHASE_FAILED) && !dut_inst_busy[0] && dut_reusable[0];

      // Safe slot reuse for Ctx0 -> (b) F2 NESTED_START while ACTIVE
      dut_ctx_gen[0] = 64'd2;
      dut_ctx_adv_gen[0] = 1'b1; step(); dut_ctx_adv_gen[0] = 1'b0;

      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd70, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);
      // Now issue nested REGION_START while ACTIVE -> FLT_NESTED_START -> CANCEL_DRAIN
      do_csrw(0, DECL_REGION_START, 8'd0);
      nested_flt_ok = dut_fault_vld[0] && (dut_fault_code[0] == FLT_NESTED_START) &&
                      (dut_phase[0] == PHASE_CANCEL_DRAIN) && dut_inst_busy[0];
      // Settle accepted op and ack fail terminal -> PHASE_FAILED (EV_ERROR, never EV_DONE)
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      step(); // W6 fail-terminal ack beat
      query_w6_event(0, dut_ctx_gen[0], rid0, ev0);
      nested_flt_ok = nested_flt_ok && (dut_phase[0] == PHASE_FAILED) && !dut_inst_busy[0] &&
                      (ev0.status == EV_ERROR) && (pmu_rdone == 32'd0);

      // (c) F1 TOUCH_WITHOUT_BINDING on Ctx1
      dut_e1_req_vld[1] = 1'b1; step(); dut_e1_req_vld[1] = 1'b0;
      f1_flt_ok = dut_fault_vld[1] && (dut_fault_code[1] == FLT_TOUCH_WITHOUT_BINDING) &&
                  (dut_phase[1] == PHASE_FAILED);

      ok = armed_flt_ok && nested_flt_ok && f1_flt_ok && (dut_waiter_bmap == 2'b00) && (pmu_rdone == 32'd0);
      case_pass[6] = ok;
      json_entries[6] = $sformatf(
        "\"07_conflict_armed_and_nested_fault\":{\"pass\":%s,\"n_scope\":\"N>=1\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"armed_flt_ok\":%s,\"nested_flt_ok\":%s,\"f1_flt_ok\":%s,\"pmu\":{\"fault\":%0d,\"region_done\":%0d,\"fail_term\":%0d}}",
        ok?"true":"false", 2'b00, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), armed_flt_ok?"true":"false", nested_flt_ok?"true":"false", f1_flt_ok?"true":"false",
        pmu_fault, pmu_rdone, pmu_fail_term
      );
    end

    // =========================================================================
    // CASE 08: Conflict — F3 ordering violations (state_free before END / with unsettled / region_done before state_free / touch after END)
    // =========================================================================
    begin
      bit f_sfree_no_end, f_sfree_outst, f_rdone_no_sfree, f_touch_after_end;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);

      // (a) state_free before END
      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd80, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;
      f_sfree_no_end = dut_fault_vld[0] && (dut_fault_code[0] == FLT_STATE_FREE_BEFORE_END) &&
                       (dut_phase[0] == PHASE_CANCEL_DRAIN);
      step(); // W6 fail-terminal ack

      // (b) state_free with outstanding ops (after safe reuse)
      dut_ctx_gen[0] = 64'd2;
      dut_ctx_adv_gen[0] = 1'b1; step(); dut_ctx_adv_gen[0] = 1'b0;
      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd81, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);
      dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
      dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;
      f_sfree_outst = dut_fault_vld[0] && (dut_fault_code[0] == FLT_STATE_FREE_WITH_OUTSTANDING) &&
                      (dut_phase[0] == PHASE_CANCEL_DRAIN) && dut_inst_busy[0];
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      step(); // W6 fail-terminal ack

      // (c) region_done before state_free
      dut_ctx_gen[0] = 64'd3;
      dut_ctx_adv_gen[0] = 1'b1; step(); dut_ctx_adv_gen[0] = 1'b0;
      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd82, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
      dut_rdone_req[0]  = 1'b1; step(); dut_rdone_req[0]  = 1'b0;
      f_rdone_no_sfree = dut_fault_vld[0] && (dut_fault_code[0] == FLT_REGION_DONE_BEFORE_SFREE) &&
                         (dut_phase[0] == PHASE_CANCEL_DRAIN);
      step(); // W6 fail-terminal ack
      query_w6_event(0, dut_ctx_gen[0], rid0, ev0);

      // (d) touch tile after END on Ctx1
      setup_rvv_mtype(1, (32'd16 << 10) | (32'd2 << 5) | 32'd2, 32'h0000_01C9);
      do_csrw(1, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(1, 64'd83, 4'd1, 1'b1, g, pk, al, e2f, rid1);
      alloc_w6_region_event(1, dut_ctx_gen[1], rid1);
      dut_op_settle_vld[1] = 1'b1; dut_op_settle_cnt[1] = 3'd1; step();
      dut_op_settle_vld[1] = 1'b0;
      dut_end_accept[1] = 1'b1; step(); dut_end_accept[1] = 1'b0;
      dut_e1_req_vld[1] = 1'b1; step(); dut_e1_req_vld[1] = 1'b0;
      f_touch_after_end = dut_fault_vld[1] && (dut_fault_code[1] == FLT_TOUCH_AFTER_END) &&
                          (dut_phase[1] == PHASE_CANCEL_DRAIN);
      step(); // W6 fail-terminal ack
      query_w6_event(1, dut_ctx_gen[1], rid1, ev1);

      ok = f_sfree_no_end && f_sfree_outst && f_rdone_no_sfree && f_touch_after_end &&
           (dut_phase[0] == PHASE_FAILED) && (dut_phase[1] == PHASE_FAILED) &&
           (ev0.status == EV_ERROR) && (ev1.status == EV_ERROR) &&
           !dut_inst_busy[0] && (pmu_rdone == 32'd0);
      case_pass[7] = ok;
      json_entries[7] = $sformatf(
        "\"08_conflict_ordering_violations\":{\"pass\":%s,\"n_scope\":\"N>=1\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"w6_ev_ctx1\":\"%s\",\"f_sfree_no_end\":%s,\"f_sfree_outst\":%s,\"f_rdone_no_sfree\":%s,\"f_touch_after_end\":%s,\"pmu\":{\"fault\":%0d,\"region_done\":%0d,\"fail_term\":%0d}}",
        ok?"true":"false", 2'b00, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), ev_status_str(ev1.status),
        f_sfree_no_end?"true":"false", f_sfree_outst?"true":"false",
        f_rdone_no_sfree?"true":"false", f_touch_after_end?"true":"false",
        pmu_fault, pmu_rdone, pmu_fail_term
      );
    end

    // =========================================================================
    // CASE 09: Ordinary redirect (ARMED / PARKED / GRANTED-before-accept) recovers to IDLE != Task cancel (N=1)
    // =========================================================================
    begin
      logic [1:0] peak_wb;
      bit redir_armed_ok, redir_parked_ok, redir_grant_ok;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      setup_rvv_mtype(1, (32'd16 << 10) | (32'd2 << 5) | 32'd2, 32'h0000_01C9);

      // (a) ARMED -> redirect clears pending (U3/U5), Ctx0 stays IDLE and can re-declare!
      do_csrw(0, DECL_REGION_START, 8'd0);
      dut_ctx_redirect[0] = 1'b1; step(); dut_ctx_redirect[0] = 1'b0;
      redir_armed_ok = !dut_pending_vld[0] && (dut_phase[0] == PHASE_IDLE) && (pmu_rclr == 32'd1);

      // (b) Ctx0 holds ACTIVE; Ctx1 PARKED -> redirect removes waiter & returns Ctx1 to IDLE (eligible again!)
      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd90, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);

      do_csrw(1, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(1, 64'd91, 4'd1, 1'b1, g, pk, al, e2f, rid1);
      peak_wb = dut_waiter_bmap;
      dut_ctx_redirect[1] = 1'b1; step(); dut_ctx_redirect[1] = 1'b0;
      redir_parked_ok = (peak_wb == 2'b10) && (dut_waiter_bmap == 2'b00) && (dut_phase[1] == PHASE_IDLE) &&
                        !dut_pending_vld[1] && !dut_region_busy[1] && (dut_phase[0] == PHASE_ACTIVE);

      // Finish Ctx0 so instance 0 becomes free
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      do_csrw(0, DECL_REGION_END, 8'd0);
      dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
      dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;
      dut_rdone_req[0]  = 1'b1; step(); dut_rdone_req[0]  = 1'b0;
      step(); // W6 ack

      // (c) Ctx1 re-declares (proving redirect recovered!) and gets GRANTED (not yet E2 accepted);
      // Ctx0 parks behind Ctx1; Ctx1 redirects -> settles unaccepted grant -> Ctx0 wakes and finishes!
      do_csrw(1, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(1, 64'd92, 4'd1, 1'b0, g, pk, al, e2f, rid1);
      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd93, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      dut_ctx_redirect[1] = 1'b1; step(); dut_ctx_redirect[1] = 1'b0;
      step(); // wake beat for Ctx0
      rid0 = dut_wake_rid[0];
      redir_grant_ok = (dut_phase[1] == PHASE_IDLE) && !dut_pending_vld[1] &&
                       dut_wake_pulse[0] && (dut_phase[0] == PHASE_GRANTED) &&
                       (dut_inst_owner[0] == 1'b0) && (pmu_gsettle == 32'd1);

      if (redir_grant_ok) begin
        alloc_w6_region_event(0, dut_ctx_gen[0], rid0);
        dispatch_granted_to_rvv(0, 4'd0, e2f);
        dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
        dut_op_settle_vld[0] = 1'b0;
        do_csrw(0, DECL_REGION_END, 8'd0);
        dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
        dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;
        dut_rdone_req[0]  = 1'b1; step(); dut_rdone_req[0]  = 1'b0;
        step();
      end
      query_w6_event(0, dut_ctx_gen[0], rid0, ev0);

      ok = redir_armed_ok && redir_parked_ok && redir_grant_ok &&
           (dut_phase[0] == PHASE_REGION_DONE) && (dut_phase[1] == PHASE_IDLE) &&
           (ev0.status == EV_DONE) && (dut_waiter_bmap == 2'b00) && !dut_inst_busy[0] &&
           (pmu_fault == 32'd0);
      case_pass[8] = ok;
      json_entries[8] = $sformatf(
        "\"09_redirect_armed_parked_granted\":{\"pass\":%s,\"n_scope\":\"N=1_only\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"redir_armed_ok\":%s,\"redir_parked_ok\":%s,\"redir_grant_ok\":%s,\"pmu\":{\"redirect_clear\":%0d,\"grant_settled\":%0d,\"region_done\":%0d}}",
        ok?"true":"false", peak_wb, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), redir_armed_ok?"true":"false", redir_parked_ok?"true":"false",
        redir_grant_ok?"true":"false", pmu_rclr, pmu_gsettle, pmu_rdone
      );
    end

    // =========================================================================
    // CASE 10: Parked Task cancel removes waiter, enters FAILED (never resumes, no region_done, N=1)
    // =========================================================================
    begin
      logic [1:0] peak_wb;
      bit cancel_parked_ok, no_resume_ok;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      setup_rvv_mtype(1, (32'd16 << 10) | (32'd2 << 5) | 32'd2, 32'h0000_01C9);

      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd100, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);

      do_csrw(1, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(1, 64'd101, 4'd1, 1'b1, g, pk, al, e2f, rid1);
      peak_wb = dut_waiter_bmap;

      // Task cancel on parked Ctx1 -> waiter removed, PHASE_FAILED (NOT IDLE!), no success region_done
      dut_ctx_cancel[1] = 1'b1; step(); dut_ctx_cancel[1] = 1'b0;
      cancel_parked_ok = (peak_wb == 2'b10) && (dut_waiter_bmap == 2'b00) && (dut_waiter_cnt == 2'd0) &&
                         (dut_phase[1] == PHASE_FAILED) && dut_region_busy[1] &&
                         dut_oblig_closed[1] && (pmu_rdone == 32'd0);

      // Re-presenting E1 on cancelled Ctx1 must NEVER resume execution!
      present_e1_and_maybe_dispatch(1, 64'd101, 4'd1, 1'b1, g, pk, al, e2f, rid1);
      no_resume_ok = !g && !al && !e2f && (dut_phase[1] == PHASE_FAILED);

      // Ctx0 finishes cleanly -> no wake for cancelled Ctx1!
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      do_csrw(0, DECL_REGION_END, 8'd0);
      dut_end_accept[0] = 1'b1; step(); dut_end_accept[0] = 1'b0;
      dut_state_free[0] = 1'b1; step(); dut_state_free[0] = 1'b0;
      dut_rdone_req[0]  = 1'b1; step(); dut_rdone_req[0]  = 1'b0;
      step(); step();
      query_w6_event(0, dut_ctx_gen[0], rid0, ev0);

      ok = cancel_parked_ok && no_resume_ok &&
           (dut_phase[0] == PHASE_REGION_DONE) && (dut_phase[1] == PHASE_FAILED) &&
           (ev0.status == EV_DONE) && !dut_inst_busy[0] &&
           (pmu_wake == 32'd0) && (pmu_rdone == 32'd1) && (pmu_fail_term == 32'd1);
      case_pass[9] = ok;
      json_entries[9] = $sformatf(
        "\"10_cancel_parked_no_resume\":{\"pass\":%s,\"n_scope\":\"N=1_only\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"cancel_parked_ok\":%s,\"no_resume_ok\":%s,\"pmu\":{\"wake\":%0d,\"region_done\":%0d,\"fail_term\":%0d}}",
        ok?"true":"false", peak_wb, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), cancel_parked_ok?"true":"false", no_resume_ok?"true":"false",
        pmu_wake, pmu_rdone, pmu_fail_term
      );
    end

    // =========================================================================
    // CASE 11: Grant taken, NOT YET accepted -> Task cancel -> drain + W6 fail-terminal settlement -> release!
    // Kills Mutant #2 (cancel-direct-release) and Mutant #3 (cancel-publishes-region-done)!
    // =========================================================================
    begin
      logic [1:0] peak_wb;
      bit drain_held_before_ack, reuse_refused, no_success_rdone, fail_term_ev_ok, peer_woke_ok;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      setup_rvv_mtype(1, (32'd16 << 10) | (32'd2 << 5) | 32'd2, 32'h0000_01C9);

      // Ctx0 gets GRANTED (not yet E2 accepted); Ctx1 parks behind it
      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd110, 4'd0, 1'b0, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);

      do_csrw(1, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(1, 64'd111, 4'd1, 1'b1, g, pk, al, e2f, rid1);
      peak_wb = dut_waiter_bmap;

      // Hold off W6 ack for 2 cycles so we strictly observe PHASE_CANCEL_DRAIN holding instance!
      tb_w6_ack_holdoff[0] = 1'b1;
      dut_ctx_cancel[0]    = 1'b1; step(); dut_ctx_cancel[0] = 1'b0;

      // Assert: instance MUST still be busy & drain record active BEFORE fail-terminal ack!
      // (Mutant #2 releases inst_busy immediately -> FAILS here!)
      // (Mutant #3 asserts w6_region_done_valid_o instead of w6_fail_term_valid_o -> FAILS here!)
      drain_held_before_ack = (dut_phase[0] == PHASE_CANCEL_DRAIN) && dut_inst_busy[0] &&
                              (dut_inst_owner[0] == 1'b0) && dut_drain_act[0] &&
                              (dut_drain_gen[0] == 64'd1) &&
                              dut_w6_fail_vld[0] && !dut_w6_rdone_vld[0] &&
                              (dut_waiter_bmap == 2'b10);

      // Attempt premature slot reuse while in CANCEL_DRAIN -> MUST be refused!
      dut_ctx_gen[0]     = 64'd2;
      dut_ctx_adv_gen[0] = 1'b1; step(); dut_ctx_adv_gen[0] = 1'b0;
      reuse_refused = !dut_reusable[0] && dut_reuse_blocked[0] && dut_inst_busy[0] &&
                      (dut_phase[0] == PHASE_CANCEL_DRAIN) && (dut_drain_gen[0] == 64'd1);

      // Now allow W6 fail-terminal ack -> instance releases & Ctx0 enters PHASE_FAILED
      tb_w6_ack_holdoff[0] = 1'b0;
      step(); // W6 ack beat (EV_ERROR stored for OLD gen=1!)
      step(); // wake beat for Ctx1
      query_w6_event(0, 64'd1, rid0, ev0);
      fail_term_ev_ok  = ev0.live && (ev0.kind == EV_KIND_REGION_DONE) && (ev0.status == EV_ERROR);
      no_success_rdone = (dut_phase[0] == PHASE_FAILED) && (pmu_rdone == 32'd0) &&
                         dut_oblig_closed[0] && dut_reusable[0];
      peer_woke_ok     = dut_wake_pulse[1] && (dut_phase[1] == PHASE_GRANTED) &&
                         (dut_waiter_bmap == 2'b00) && (dut_inst_owner[0] == 1'b1);
      rid1 = dut_wake_rid[1];

      // Ctx1 runs to region_done
      if (peer_woke_ok) begin
        alloc_w6_region_event(1, dut_ctx_gen[1], rid1);
        dispatch_granted_to_rvv(1, 4'd1, e2f);
        dut_op_settle_vld[1] = 1'b1; dut_op_settle_cnt[1] = 3'd1; step();
        dut_op_settle_vld[1] = 1'b0;
        do_csrw(1, DECL_REGION_END, 8'd0);
        dut_end_accept[1] = 1'b1; step(); dut_end_accept[1] = 1'b0;
        dut_state_free[1] = 1'b1; step(); dut_state_free[1] = 1'b0;
        dut_rdone_req[1]  = 1'b1; step(); dut_rdone_req[1]  = 1'b0;
        step();
      end
      query_w6_event(1, dut_ctx_gen[1], rid1, ev1);

      ok = drain_held_before_ack && reuse_refused && fail_term_ev_ok && no_success_rdone &&
           peer_woke_ok && (dut_phase[0] == PHASE_FAILED) && (dut_phase[1] == PHASE_REGION_DONE) &&
           (ev0.status == EV_ERROR) && (ev1.status == EV_DONE) && !dut_inst_busy[0] &&
           (pmu_rdone == 32'd1) && (pmu_fail_term == 32'd1);
      case_pass[10] = ok;
      json_entries[10] = $sformatf(
        "\"11_cancel_grant_before_accept\":{\"pass\":%s,\"n_scope\":\"N=1_only\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"w6_ev_ctx1\":\"%s\",\"drain_held_before_ack\":%s,\"reuse_refused\":%s,\"fail_term_ev_ok\":%s,\"no_success_rdone\":%s,\"peer_woke_ok\":%s,\"pmu\":{\"region_done\":%0d,\"fail_term\":%0d}}",
        ok?"true":"false", peak_wb, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), ev_status_str(ev1.status),
        drain_held_before_ack?"true":"false", reuse_refused?"true":"false",
        fail_term_ev_ok?"true":"false", no_success_rdone?"true":"false", peer_woke_ok?"true":"false",
        pmu_rdone, pmu_fail_term
      );
    end

    // =========================================================================
    // CASE 12: ACTIVE with 2 in-flight accepted ops -> Task cancel -> real drain + gen-reuse refusal -> fail terminal -> peer wake!
    // Kills Mutant #2 (cancel-direct-release) and Mutant #3 (cancel-publishes-region-done)!
    // =========================================================================
    begin
      logic [1:0] peak_wb;
      bit held_while_inflight, gen_bypass_refused, settled_then_fail_ev, peer_done_ok;
      reset_all();
      setup_rvv_mtype(0, (32'd16 << 10) | (32'd1 << 5) | 32'd1, 32'h0000_00D2);
      setup_rvv_mtype(1, (32'd16 << 10) | (32'd2 << 5) | 32'd2, 32'h0000_01C9);

      // Ctx0 acquires instance 0 and accepts 2 real VME ops into RvvCore
      do_csrw(0, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(0, 64'd120, 4'd0, 1'b1, g, pk, al, e2f, rid0);
      alloc_w6_region_event(0, dut_ctx_gen[0], rid0);
      dispatch_granted_to_rvv(0, 4'd1, nt_f);

      // Ctx1 parks behind Ctx0
      do_csrw(1, DECL_REGION_START, 8'd0);
      present_e1_and_maybe_dispatch(1, 64'd121, 4'd2, 1'b1, g, pk, al, e2f, rid1);
      peak_wb = dut_waiter_bmap;

      // Cancel Ctx0 while 2 ops are in-flight!
      dut_ctx_cancel[0] = 1'b1; step(); dut_ctx_cancel[0] = 1'b0;
      held_while_inflight = (dut_phase[0] == PHASE_CANCEL_DRAIN) && (dut_unsettled[0] == 7'd2) &&
                            dut_inst_busy[0] && (dut_inst_owner[0] == 1'b0) &&
                            dut_drain_act[0] && !dut_w6_fail_vld[0] && !dut_w6_rdone_vld[0] &&
                            (dut_waiter_bmap == 2'b10);

      // Settle 1 of 2 ops; still 1 in-flight -> attempt ctx_advance_gen to try bypassing drain!
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      dut_ctx_gen[0]     = 64'd9; // try bumping gen without settling!
      dut_ctx_adv_gen[0] = 1'b1; step(); dut_ctx_adv_gen[0] = 1'b0;
      gen_bypass_refused = !dut_reusable[0] && dut_reuse_blocked[0] && dut_inst_busy[0] &&
                           (dut_unsettled[0] == 7'd1) && (dut_drain_gen[0] == 64'd1) &&
                           !dut_w6_fail_vld[0] && !dut_w6_rdone_vld[0];

      // Settle final op -> fail_term_valid asserts (NEVER region_done!), W6 acks EV_ERROR -> Ctx1 wakes!
      dut_op_settle_vld[0] = 1'b1; dut_op_settle_cnt[0] = 3'd1; step();
      dut_op_settle_vld[0] = 1'b0;
      // Verify w6_fail_term_valid_o asserted & w6_region_done_valid_o == 0 BEFORE ack edge
      settled_then_fail_ev = dut_w6_fail_vld[0] && !dut_w6_rdone_vld[0] && (dut_w6_fail_gen[0] == 64'd1);
      step(); // W6 ack beat
      step(); // wake beat for Ctx1
      query_w6_event(0, 64'd1, rid0, ev0);
      settled_then_fail_ev = settled_then_fail_ev && ev0.live && (ev0.status == EV_ERROR) &&
                             (dut_phase[0] == PHASE_FAILED) && dut_reusable[0] && (pmu_rdone == 32'd0);

      peer_done_ok = dut_wake_pulse[1] && (dut_phase[1] == PHASE_GRANTED) && (dut_inst_owner[0] == 1'b1);
      rid1 = dut_wake_rid[1];
      if (peer_done_ok) begin
        alloc_w6_region_event(1, dut_ctx_gen[1], rid1);
        dispatch_granted_to_rvv(1, 4'd2, e2f);
        dut_op_settle_vld[1] = 1'b1; dut_op_settle_cnt[1] = 3'd1; step();
        dut_op_settle_vld[1] = 1'b0;
        do_csrw(1, DECL_REGION_END, 8'd0);
        dut_end_accept[1] = 1'b1; step(); dut_end_accept[1] = 1'b0;
        dut_state_free[1] = 1'b1; step(); dut_state_free[1] = 1'b0;
        dut_rdone_req[1]  = 1'b1; step(); dut_rdone_req[1]  = 1'b0;
        step();
      end
      query_w6_event(1, dut_ctx_gen[1], rid1, ev1);
      peer_done_ok = peer_done_ok && (dut_phase[1] == PHASE_REGION_DONE) && (ev1.status == EV_DONE);

      ok = held_while_inflight && gen_bypass_refused && settled_then_fail_ev && peer_done_ok &&
           (dut_phase[0] == PHASE_FAILED) && (dut_phase[1] == PHASE_REGION_DONE) &&
           (dut_waiter_bmap == 2'b00) && !dut_inst_busy[0] &&
           (pmu_rdone == 32'd1) && (pmu_fail_term == 32'd1);
      case_pass[11] = ok;
      json_entries[11] = $sformatf(
        "\"12_cancel_active_inflight_gen_guard\":{\"pass\":%s,\"n_scope\":\"N=1_only\",\"waiter_bitmap_peak\":\"%02b\",\"waiter_bitmap_final\":\"%02b\",\"terminal_ctx0\":\"%s\",\"terminal_ctx1\":\"%s\",\"w6_ev_ctx0\":\"%s\",\"w6_ev_ctx1\":\"%s\",\"held_while_inflight\":%s,\"gen_bypass_refused\":%s,\"settled_then_fail_ev\":%s,\"peer_done_ok\":%s,\"pmu\":{\"region_done\":%0d,\"fail_term\":%0d}}",
        ok?"true":"false", peak_wb, dut_waiter_bmap, phase_to_terminal(dut_phase[0]), phase_to_terminal(dut_phase[1]),
        ev_status_str(ev0.status), ev_status_str(ev1.status),
        held_while_inflight?"true":"false", gen_bypass_refused?"true":"false",
        settled_then_fail_ev?"true":"false", peer_done_ok?"true":"false", pmu_rdone, pmu_fail_term
      );
    end

    // =========================================================================
    // CASE 13 (D-29 interface-only sanity): N=2 fixed RR free-instance selector + 3rd ctx parks
    // =========================================================================
    begin
      logic [0:0] g0_inst, g1_inst;
      logic [2:0] peak_wb_n2;
      bit rr_ok;
      n2_rstn = 1'b0;
      n2_gen[0] = 64'd1; n2_gen[1] = 64'd1; n2_gen[2] = 64'd1;
      repeat (2) step();
      n2_rstn = 1'b1; step();

      n2_dwr_vld = 3'b111;
      n2_dwr_kind[0] = DECL_REGION_START;
      n2_dwr_kind[1] = DECL_REGION_START;
      n2_dwr_kind[2] = DECL_REGION_START;
      step();
      n2_dwr_vld = 3'b000;

      // Ctx0 -> inst 0; Ctx1 -> inst 1; Ctx2 -> parked!
      n2_e1_req[0] = 1'b1; #1; g0_inst = n2_e1_ginst[0]; step(); n2_e1_req[0] = 1'b0;
      n2_e1_req[1] = 1'b1; #1; g1_inst = n2_e1_ginst[1]; step(); n2_e1_req[1] = 1'b0;
      n2_e1_req[2] = 1'b1; step(); n2_e1_req[2] = 1'b0;
      peak_wb_n2 = n2_wbmap;

      // Finish Ctx0 (inst 0) -> Ctx2 wakes onto inst 0
      n2_e2_acc[0] = 1'b1; n2_e2_cnt[0] = 3'd1; step(); n2_e2_acc[0] = 1'b0;
      n2_settle[0] = 1'b1; n2_set_cnt[0] = 3'd1; step(); n2_settle[0] = 1'b0;
      n2_end_acc[0] = 1'b1; step(); n2_end_acc[0] = 1'b0;
      n2_sfree[0] = 1'b1; step(); n2_sfree[0] = 1'b0;
      n2_rdreq[0] = 1'b1; step(); n2_rdreq[0] = 1'b0;
      n2_w6_rd_ack[0] = 1'b1; step(); n2_w6_rd_ack[0] = 1'b0;
      step(); // wake beat

      rr_ok = (g0_inst == 1'b0) && (g1_inst == 1'b1) && (peak_wb_n2 == 3'b100) &&
              n2_wake[2] && (n2_winst[2] == 1'b0) && (n2_wbmap == 3'b000) &&
              (n2_ibusy == 2'b11) && (n2_iowner[0] == 2'd2) && (n2_iowner[1] == 2'd1);
      case_pass[12] = rr_ok;
      json_entries[12] = $sformatf(
        "\"13_iface_n2_rr_free_instance\":{\"pass\":%s,\"n_scope\":\"N>1_iface_only\",\"waiter_bitmap_peak\":\"%03b\",\"waiter_bitmap_final\":\"%03b\",\"g0_inst\":%0d,\"g1_inst\":%0d,\"woke_inst\":%0d}",
        rr_ok?"true":"false", peak_wb_n2, n2_wbmap, g0_inst, g1_inst, n2_winst[2]
      );
    end

    // Emit final JSON report
    begin
      bit all_pass;
      all_pass = 1'b1;
      for (int i = 0; i < 13; i++) begin
        all_pass = all_pass && case_pass[i];
      end
      $display("===C044_REGION_JSON_BEGIN===");
      $display("{");
      $display("  \"schema\": \"cn_c044_region_lease_tb/v1\",");
      $display("  \"overall_pass\": %s,", all_pass ? "true" : "false");
      $display("  \"mandatory_count\": 12,");
      $display("  \"cases\": {");
      for (int i = 0; i < 13; i++) begin
        $display("    %s%s", json_entries[i], (i < 12) ? "," : "");
      end
      $display("  }");
      $display("}");
      $display("===C044_REGION_JSON_END===");
      if (!all_pass) begin
        $fatal(1, "C044 region lease TB failed");
      end
      $finish;
    end
  end

endmodule
