// vme_decl_front.sv — C045 (W3-03) Per-Context VME mode/transition, seed/chain,
// drain-whitelist, and F1..F8 protocol fault enforcement front-end.
//
// Sits at the RvvFrontEnd settlement point (connected to `mode_check_*` and
// driving `mode_policy_reject_o`), fed by per-program-slot sealed policies from
// `vme_policy_store.sv` and synchronized with C044 `vme_region_lease.sv`.
//
// Key contract invariants enforced:
//   1. Table-driven mode & transition checking: queries ONLY the active resident
//      slot's sealed policy (`ctx_policy_i[c]`). Never hardcodes the 4 reference
//      rows as a global whitelist; tail templates (tm=9) and future C048
//      templates pass according to their own sealed tables.
//   2. CLEARED -> mode restore path: inter-block `vset*` (outside asm block)
//      transitions `mode -> MODE_ST_CLEARED` when allowed by the kernel table;
//      any tile access in `MODE_ST_CLEARED` without an intervening `mset*`
//      restore preamble is rejected (`PFLT_MISSING_RESTORE_PREAMBLE`, F8).
//      `vset*` inside a controlled asm block is rejected (`PFLT_VSET_INSIDE_ASM_BLOCK`).
//   3. Hardware-disabled INT8 (`mtwiden == 2'd3`), field-bound clamp violations
//      (`tm > 16`, `tk > tk_max`, reserved bits), illegal `frm in {5,6,7}`, and
//      narrowing (`vfncvtbf16.f.f.w`) with `frm != 0` are fail-stop F8 faults.
//      Arithmetic overflow/underflow/NaN/inexact are NEVER treated as F1..F8.
//   4. Seed & chain table: FIRST / CONTINUE / FINAL / single-step FIRST|FINAL
//      bind `chain_id <-> dst_tile_mask` against the sealed chain table.
//      FIRST and single-step FIRST|FINAL require ALL tiles in `dst_tile_mask`
//      to be explicitly seeded (`vtzero`/`vtmv.t.v`/`vtle`, no implicit zeroing).
//      FINAL never releases and never auto-drains; post-FINAL only sealed
//      drain-whitelist instructions (`vtmv.v.t`, `vfncvtbf16.f.f.w`, `vse16.v`)
//      plus legal mode alternation are permitted until END.
//   5. Full F1..F8 fail-stop enforcement & A7 OBS/PMU counter exports.
`timescale 1ns/1ps

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module vme_decl_front
  import vme_policy_pkg::*;
  import vme_region_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = 2,
  parameter int unsigned N             = 4,
  parameter int unsigned CTX_BITS      = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  parameter int unsigned GEN_BITS      = 64,
  parameter int unsigned COUNTER_BITS  = 32
) (
  input  logic                                               clk_i,
  input  logic                                               rst_ni,

  // Per-Context lifecycle & control
  input  logic [CONTEXT_COUNT-1:0]                           ctx_reset_i,
  input  logic [CONTEXT_COUNT-1:0][GEN_BITS-1:0]             ctx_gen_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_redirect_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_cancel_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_task_exit_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_inside_asm_block_i,
  // C048 lane-granular in-block classification: when valid, the lane's own
  // settling-PC/owner/slot lookup owns the answer; the per-Context bit is the
  // legacy fan-out only (unit benches leave valid low).
  input  logic [N-1:0]                                       mode_check_inside_asm_block_i,
  input  logic [N-1:0]                                       mode_check_inside_valid_i,
  // Native mode: no installed/matching range table for this lane's slot is
  // NOT "outside the block". Such a settling lane is rejected (fault), never
  // classified by the legacy per-Context fallback.
  input  logic [N-1:0]                                       mode_check_range_missing_i,

  // Active per-Context sealed policy from vme_policy_store
  input  slot_policy_t                                       ctx_policy_i [CONTEXT_COUNT],

  // C044 vme_region_lease status & fault integration
  input  logic [CONTEXT_COUNT-1:0][2:0]                      lease_phase_i,
  // Real same-beat E1 grant for this Context (not e1_req, not IDLE).
  input  logic [CONTEXT_COUNT-1:0]                           e1_grant_i,
  input  logic [CONTEXT_COUNT-1:0]                           lease_fault_valid_i,
  input  logic [CONTEXT_COUNT-1:0][4:0]                      lease_fault_code_i,

  // Software declaration writes (csrw cn_vdecl) & explicit END acceptance
  input  logic [CONTEXT_COUNT-1:0]                           decl_wr_valid_i,
  input  logic [CONTEXT_COUNT-1:0][2:0]                      decl_wr_kind_i,
  input  logic [CONTEXT_COUNT-1:0][7:0]                      decl_wr_chain_id_i,
  input  logic [CONTEXT_COUNT-1:0]                           end_accept_i,

  // E2 accepted-beat lines from RvvFrontEnd (0301 + 0302)
  input  logic [N-1:0]                                       e2_accept_valid_i,
  input  logic [N-1:0][CTX_BITS-1:0]                         e2_accept_ctx_i,
  input  logic [N-1:0][3:0]                                  e2_accept_op_class_i,
  input  logic [N-1:0]                                       e2_accept_is_tile_i,
  input  logic [CONTEXT_COUNT-1:0]                           e2_parked_accept_err_i,

  // Settlement-point lines from RvvFrontEnd (0202 + 0302)
  input  logic [N-1:0]                                       mode_check_inst_valid_i,
  input  logic [N-1:0][3:0]                                  mode_check_op_class_i,
  input  RVVConfigState                                      mode_check_state_i [N-1:0],
  input  logic [N-1:0][CTX_BITS-1:0]                         mode_check_ctx_i,
  input  logic [N-1:0][3:0]                                  mode_check_tile_idx_i,
  input  logic [N-1:0][1:0]                                  mode_check_seed_kind_i,
  input  logic [N-1:0][2:0]                                  mode_check_frm_i,
  input  logic [N-1:0]                                       mode_check_clamp_viol_i,
  input  logic [N-1:0]                                       mode_check_mset_is_tn_i,
  input  logic [N-1:0]                                       mode_check_prev_vl_nz_i,
  input  logic [N-1:0]                                       mode_check_settle_fire_i,

  // Combinational rejection output -> RvvCore.mode_policy_reject_i
  output logic [N-1:0]                                       mode_policy_reject_o,

  // Fail-stop fault outputs (ctx_fault_pulse_o feeds vme_region_lease.ctx_fault_i)
  output logic [CONTEXT_COUNT-1:0]                           ctx_fault_pulse_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_failed_o,
  output logic [CONTEXT_COUNT-1:0][5:0]                      ctx_fault_code_o,
  output logic [CONTEXT_COUNT-1:0][3:0]                      ctx_fault_group_o,

  // Read-only state projections (for C046 consumer & testbench assertions)
  output logic [CONTEXT_COUNT-1:0][3:0]                      ctx_mode_state_o,
  output logic [CONTEXT_COUNT-1:0][15:0]                     ctx_tile_seeded_o,
  output logic [CONTEXT_COUNT-1:0][POL_MAX_CHAINS-1:0][1:0]  ctx_chain_state_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_drain_active_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_pending_valid_o,
  output logic [CONTEXT_COUNT-1:0][2:0]                      ctx_pending_kind_o,
  output logic [CONTEXT_COUNT-1:0][7:0]                      ctx_pending_chain_id_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_end_accepted_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_open_chain_any_o,
  output logic [CONTEXT_COUNT-1:0][7:0]                      ctx_final_drain_wl_o,

  // A7 PMU / OBS counters (OBS-07/09/10)
  output logic [COUNTER_BITS-1:0]                            pmu_mode_check_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_mode_trans_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_mode_restore_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_mode_reject_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_chain_first_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_chain_continue_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_chain_final_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_chain_single_ff_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_drain_op_cnt_o,
  output logic [7:0][COUNTER_BITS-1:0]                       pmu_fault_group_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_redirect_sticky_cnt_o
);

  // ---------------------------------------------------------------------------
  // Per-Context state
  // ---------------------------------------------------------------------------
  logic [GEN_BITS-1:0]                     ctx_gen_q        [CONTEXT_COUNT];
  logic [3:0]                              mode_state_q     [CONTEXT_COUNT];
  logic [15:0]                             tile_seeded_q    [CONTEXT_COUNT];
  logic [POL_MAX_CHAINS-1:0][1:0]          chain_state_q    [CONTEXT_COUNT];
  logic                                    end_accepted_q   [CONTEXT_COUNT];
  logic                                    failed_q         [CONTEXT_COUNT];
  logic [5:0]                              fault_code_q     [CONTEXT_COUNT];
  logic [3:0]                              fault_group_q    [CONTEXT_COUNT];

  // Per-Context armed declaration (E2 single-consume, mirrors C044 U1..U5)
  logic                                    pend_valid_q     [CONTEXT_COUNT];
  logic [2:0]                              pend_kind_q      [CONTEXT_COUNT];
  logic [7:0]                              pend_cid_q       [CONTEXT_COUNT];
  logic [GEN_BITS-1:0]                     pend_gen_q       [CONTEXT_COUNT];

  // 1-stage E2->Settlement pipeline aligned with RvvFrontEnd inst_q[N-1:0]
  typedef struct packed {
    logic       valid;
    logic [2:0] kind;
    logic [7:0] chain_id;
    logic [5:0] e2_err;
  } lane_decl_t;

  lane_decl_t lane_decl_q [N-1:0];

  // ---------------------------------------------------------------------------
  // Helper functions
  // ---------------------------------------------------------------------------
  function automatic logic [23:0] pack_mtype(input RVVConfigState st);
    return {st.tm, 2'b00, st.tk, 3'b000, st.mtwiden};
  endfunction

  function automatic logic [8:0] pack_vtype(input RVVConfigState st);
    return {st.altfmt, st.ma, st.ta, st.sew, st.lmul_orig};
  endfunction

  function automatic logic is_tile_class(input logic [3:0] cls);
    return (cls >= VME_OP_TILE_SEED) && (cls <= VME_OP_TILE_DISCARD);
  endfunction

  function automatic logic is_chain_decl_kind(input logic [2:0] k);
    return (k == PDECL_CHAIN_FIRST) || (k == PDECL_CHAIN_CONTINUE) ||
           (k == PDECL_CHAIN_FINAL) || (k == PDECL_CHAIN_FIRST_FINAL);
  endfunction

  function automatic void find_mode(
    input  slot_policy_t pol,
    input  logic [23:0]  mt,
    input  logic [8:0]   vt,
    output logic         found,
    output logic         enabled,
    output logic [3:0]   state_id
  );
    found    = 1'b0;
    enabled  = 1'b0;
    state_id = MODE_ST_NONE;
    for (int m = 0; m < POL_MAX_MODES; m++) begin
      if (!found && pol.modes[m].valid &&
          (pol.modes[m].mtype == mt) && (pol.modes[m].vtype == vt)) begin
        found    = 1'b1;
        enabled  = pol.modes[m].enabled;
        state_id = 4'(MODE_ST_BASE + m);
      end
    end
  endfunction

  function automatic void find_chain(
    input  slot_policy_t pol,
    input  logic [7:0]   cid,
    output logic         found,
    output logic [2:0]   cidx
  );
    found = 1'b0;
    cidx  = 3'd0;
    for (int k = 0; k < POL_MAX_CHAINS; k++) begin
      if (!found && pol.chains[k].valid && (pol.chains[k].chain_id == cid)) begin
        found = 1'b1;
        cidx  = k[2:0];
      end
    end
  endfunction

  function automatic logic [5:0] map_lease_fault(input logic [4:0] lcode);
    unique case (lcode)
      FLT_ARMED_CONFLICT:               return PFLT_ARMED_CONFLICT;
      FLT_NESTED_START:                 return PFLT_NESTED_START;
      FLT_UNKNOWN_KIND:                 return PFLT_UNKNOWN_KIND;
      FLT_TOUCH_WITHOUT_BINDING:        return PFLT_TOUCH_WITHOUT_BINDING;
      FLT_TOUCH_AFTER_END:              return PFLT_TOUCH_AFTER_END;
      FLT_EXIT_WITHOUT_END:             return PFLT_EXIT_WITHOUT_END;
      FLT_EXIT_BEFORE_REGION_DONE:      return PFLT_EXIT_BEFORE_REGION_DONE;
      FLT_STALE_GENERATION:             return PFLT_STALE_GENERATION;
      FLT_CONSUME_WITHOUT_PENDING:      return PFLT_CONSUME_WITHOUT_PENDING;
      FLT_ACCEPTED_WHILE_PARKED:        return PFLT_ACCEPTED_WHILE_PARKED;
      FLT_ACCEPTED_WITHOUT_GRANT:       return PFLT_ACCEPTED_WITHOUT_GRANT;
      FLT_STATE_FREE_BEFORE_END,
      FLT_STATE_FREE_WITH_OUTSTANDING,
      FLT_REGION_DONE_BEFORE_END,
      FLT_REGION_DONE_WITH_OUTSTANDING,
      FLT_REGION_DONE_BEFORE_SFREE:     return PFLT_ORDERING_VIOL;
      default:                          return PFLT_NONE;
    endcase
  endfunction

  // ---------------------------------------------------------------------------
  // Combinational settlement-point evaluator (lanes 0..N-1 in program order)
  // ---------------------------------------------------------------------------
  logic [N-1:0]      lane_reject;
  logic [5:0]        lane_fault_code [N-1:0];
  logic [N-1:0]      lane_mode_check;
  logic [N-1:0]      lane_mode_trans;
  logic [N-1:0]      lane_mode_restore;
  logic [N-1:0]      lane_drain_op;
  logic [N-1:0]      lane_chain_first;
  logic [N-1:0]      lane_chain_cont;
  logic [N-1:0]      lane_chain_final;
  logic [N-1:0]      lane_chain_sff;

  logic [3:0]                     work_mode   [CONTEXT_COUNT];
  logic [15:0]                    work_seeded [CONTEXT_COUNT];
  logic [POL_MAX_CHAINS-1:0][1:0] work_chain  [CONTEXT_COUNT];

  logic [CONTEXT_COUNT-1:0]       async_fault_valid;
  logic [5:0]                     async_fault_code [CONTEXT_COUNT];
  logic [CONTEXT_COUNT-1:0]       ctx_lane_fault_valid;
  logic [5:0]                     ctx_lane_fault_code [CONTEXT_COUNT];

  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      work_mode[c]              = mode_state_q[c];
      work_seeded[c]            = tile_seeded_q[c];
      work_chain[c]             = chain_state_q[c];
      ctx_lane_fault_valid[c]   = 1'b0;
      ctx_lane_fault_code[c]    = PFLT_NONE;

      ctx_mode_state_o[c]       = mode_state_q[c];
      ctx_tile_seeded_o[c]      = tile_seeded_q[c];
      ctx_chain_state_o[c]      = chain_state_q[c];
      ctx_pending_valid_o[c]    = pend_valid_q[c];
      ctx_pending_kind_o[c]     = pend_kind_q[c];
      ctx_pending_chain_id_o[c] = pend_cid_q[c];
      ctx_end_accepted_o[c]     = end_accepted_q[c];
      ctx_failed_o[c]           = failed_q[c];
      ctx_fault_code_o[c]       = fault_code_q[c];
      ctx_fault_group_o[c]      = fault_group_q[c];
      ctx_final_drain_wl_o[c]   = ctx_policy_i[c].valid ? ctx_policy_i[c].drain_whitelist : 8'd0;

      begin : drain_proj
        automatic logic any_open, any_fin;
        any_open = 1'b0;
        any_fin  = 1'b0;
        for (int k = 0; k < POL_MAX_CHAINS; k++) begin
          if (chain_state_q[c][k] == CHAIN_ST_OPEN)      any_open = 1'b1;
          if (chain_state_q[c][k] == CHAIN_ST_FINALIZED) any_fin  = 1'b1;
        end
        ctx_open_chain_any_o[c] = any_open;
        ctx_drain_active_o[c]   = any_fin && !any_open && !end_accepted_q[c];
      end : drain_proj
    end

    // ---- Settlement-point per-lane checks (0..N-1) ----
    for (int i = 0; i < N; i++) begin : lane_eval
      automatic int c;
      automatic logic [3:0]  cls;
      automatic logic [23:0] mt;
      automatic logic [8:0]  vt;
      automatic logic [3:0]  tidx;
      automatic logic [15:0] tbit;
      automatic slot_policy_t pol;
      automatic logic        m_found, m_en;
      automatic logic [3:0]  m_st;
      automatic logic        c_found;
      automatic logic [2:0]  c_idx;
      automatic logic        any_open, any_fin, in_final_drain;
      automatic logic        tile_in_finalized;
      automatic logic        lane_inside_block;
      automatic logic        rej;
      automatic logic [5:0]  fcode;

      c    = (CONTEXT_COUNT == 1 || 32'(mode_check_ctx_i[i]) >= CONTEXT_COUNT)
             ? 0 : int'(mode_check_ctx_i[i]);
      cls  = mode_check_op_class_i[i];
      mt   = pack_mtype(mode_check_state_i[i]);
      vt   = pack_vtype(mode_check_state_i[i]);
      tidx = mode_check_tile_idx_i[i];
      tbit = 16'd1 << tidx;
      pol  = ctx_policy_i[c];
      lane_inside_block = mode_check_inside_valid_i[i]
                          ? mode_check_inside_asm_block_i[i]
                          : ctx_inside_asm_block_i[c];

      rej                  = 1'b0;
      fcode                = PFLT_NONE;
      lane_mode_check[i]   = 1'b0;
      lane_mode_trans[i]   = 1'b0;
      lane_mode_restore[i] = 1'b0;
      lane_drain_op[i]     = 1'b0;
      lane_chain_first[i]  = 1'b0;
      lane_chain_cont[i]   = 1'b0;
      lane_chain_final[i]  = 1'b0;
      lane_chain_sff[i]    = 1'b0;

      any_open = 1'b0;
      any_fin  = 1'b0;
      tile_in_finalized = 1'b0;
      for (int k = 0; k < POL_MAX_CHAINS; k++) begin
        if (work_chain[c][k] == CHAIN_ST_OPEN) any_open = 1'b1;
        if (work_chain[c][k] == CHAIN_ST_FINALIZED) begin
          any_fin = 1'b1;
          if (pol.chains[k].valid && ((pol.chains[k].dst_tile_mask & tbit) != 16'd0))
            tile_in_finalized = 1'b1;
        end
      end
      in_final_drain = any_fin && !any_open && !end_accepted_q[c];

      if (mode_check_inst_valid_i[i]) begin
        // 0. Fail-stop: once Context failed, reject further VME/tile/mode ops
        if (failed_q[c] && (cls == VME_OP_MSET || cls == VME_OP_MSET_DIM || is_tile_class(cls))) begin
          rej   = 1'b1;
          fcode = fault_code_q[c];
        end

        // 1. E2-detected F5/F6 error carried with this lane
        if (!rej && lane_decl_q[i].valid && (lane_decl_q[i].e2_err != PFLT_NONE)) begin
          rej   = 1'b1;
          fcode = lane_decl_q[i].e2_err;
        end

        // 2. Illegal rounding mode frm in {5,6,7} or narrowing frm != 0 (F8)
        if (!rej && (cls == VME_OP_VEC_NARROW)) begin
          if (mode_check_frm_i[i] >= 3'd5) begin
            rej   = 1'b1;
            fcode = PFLT_FRM_ILLEGAL;
          end else if (mode_check_frm_i[i] != 3'd0) begin
            rej   = 1'b1;
            fcode = PFLT_NARROW_ILLEGAL_FRM;
          end
        end else if (!rej && (cls == VME_OP_TILE_MAC) && (mode_check_frm_i[i] >= 3'd5)) begin
          rej   = 1'b1;
          fcode = PFLT_FRM_ILLEGAL;
        end

        // 3. Native range-table absence is a hard rejection: a lane whose
        // sealed asm-range lookup found no installed table is never treated
        // as an inter-block instruction.
        // Only a vset* class depends on the asm-block classification. A missing
        // range table must not fault VTZERO/MAC/other settling lanes: launch
        // eligibility is the launch gate's job.
        if (!rej && mode_check_inside_valid_i[i] && mode_check_range_missing_i[i] &&
            (cls == VME_OP_VSET)) begin
          rej   = 1'b1;
          fcode = PFLT_SLOT_NOT_RESIDENT;
        end

        // 4. Mode & configuration instruction checks (table-driven per slot!)
        if (!rej && (cls == VME_OP_MSET || cls == VME_OP_MSET_DIM)) begin
          lane_mode_check[i] = 1'b1;
          if (!pol.valid || !pol.is_vme) begin
            rej   = 1'b1;
            fcode = PFLT_SLOT_NOT_RESIDENT;
          end else if (mode_check_clamp_viol_i[i]) begin
            rej   = 1'b1;
            fcode = PFLT_FIELD_BOUND_VIOL;
          end else if (mode_check_state_i[i].mtwiden == 2'd3) begin
            rej   = 1'b1;
            fcode = PFLT_DISABLED_MODE;
          end else if ((cls == VME_OP_MSET_DIM) && mode_check_mset_is_tn_i[i]) begin
            if ((work_mode[c] == MODE_ST_NONE) || (work_mode[c] == MODE_ST_CLEARED)) begin
              rej   = 1'b1;
              fcode = (work_mode[c] == MODE_ST_CLEARED) ? PFLT_MISSING_RESTORE_PREAMBLE
                                                        : PFLT_MT_UNCONFIGURED;
            end else if (mode_check_prev_vl_nz_i[i] &&
                         !pol.trans_allowed[work_mode[c]][work_mode[c]]) begin
              rej   = 1'b1;
              fcode = PFLT_TRANSITION_NOT_IN_TABLE;
            end else if (mode_check_prev_vl_nz_i[i]) begin
              lane_mode_trans[i] = 1'b1;
            end
          end else begin
            find_mode(pol, mt, vt, m_found, m_en, m_st);
            if (!m_found) begin
              rej   = 1'b1;
              fcode = PFLT_MODE_NOT_IN_TABLE;
            end else if (!m_en) begin
              rej   = 1'b1;
              fcode = PFLT_DISABLED_MODE;
            end else if (!pol.trans_allowed[work_mode[c]][m_st]) begin
              rej   = 1'b1;
              fcode = PFLT_TRANSITION_NOT_IN_TABLE;
            end else if ((work_mode[c] == MODE_ST_CLEARED) &&
                         !pol.trans_restore[MODE_ST_CLEARED][m_st]) begin
              rej   = 1'b1;
              fcode = PFLT_MISSING_RESTORE_PREAMBLE;
            end else begin
              lane_mode_trans[i]   = 1'b1;
              lane_mode_restore[i] = (work_mode[c] == MODE_ST_CLEARED);
              work_mode[c]         = m_st;
            end
          end
        end else if (!rej && (cls == VME_OP_VSET)) begin
          if (pol.valid && pol.is_vme) begin
            lane_mode_check[i] = 1'b1;
            if (mode_check_clamp_viol_i[i]) begin
              rej   = 1'b1;
              fcode = PFLT_FIELD_BOUND_VIOL;
            end else if (lane_inside_block) begin
              rej   = 1'b1;
              fcode = PFLT_VSET_INSIDE_ASM_BLOCK;
            end else if (work_mode[c] >= MODE_ST_BASE) begin
              if (!pol.trans_allowed[work_mode[c]][MODE_ST_CLEARED]) begin
                rej   = 1'b1;
                fcode = PFLT_TRANSITION_NOT_IN_TABLE;
              end else begin
                lane_mode_trans[i] = 1'b1;
                work_mode[c]       = MODE_ST_CLEARED;
              end
            end
          end
        end

        // 4. Tile access checks (mode residency + F1/F3 binding + F7 seed/chain/drain)
        if (!rej && is_tile_class(cls)) begin
          lane_mode_check[i] = 1'b1;
          // 4a. F3 (touch after END) & F1 (touch without binding)
          if (end_accepted_q[c] ||
              (lease_phase_i[c] == PHASE_END_DRAIN) ||
              (lease_phase_i[c] == PHASE_REGION_DONE)) begin
            rej   = 1'b1;
            fcode = PFLT_TOUCH_AFTER_END;
          end else if (lease_phase_i[c] != PHASE_ACTIVE) begin
            rej   = 1'b1;
            fcode = PFLT_TOUCH_WITHOUT_BINDING;
          end

          // 4b. Mode table & CLEARED restore check (F8)
          if (!rej) begin
            if (!pol.valid || !pol.is_vme) begin
              rej   = 1'b1;
              fcode = PFLT_SLOT_NOT_RESIDENT;
            end else if (work_mode[c] == MODE_ST_CLEARED) begin
              rej   = 1'b1;
              fcode = PFLT_MISSING_RESTORE_PREAMBLE;
            end else if (work_mode[c] == MODE_ST_NONE) begin
              rej   = 1'b1;
              fcode = PFLT_MT_UNCONFIGURED;
            end else if (mode_check_state_i[i].mtwiden == 2'd3) begin
              rej   = 1'b1;
              fcode = PFLT_DISABLED_MODE;
            end else begin
              find_mode(pol, mt, vt, m_found, m_en, m_st);
              if (!m_found) begin
                rej   = 1'b1;
                fcode = PFLT_MODE_NOT_IN_TABLE;
              end else if (!m_en) begin
                rej   = 1'b1;
                fcode = PFLT_DISABLED_MODE;
              end
            end
          end

          // 4b2. Destination-tile field alignment for the vtzero seed (mirror
          // of the physical de2 VTZERO check_mtd_align gate): a vtzero whose
          // mtd in rd[4:1] is not aligned to the effective matrix element
          // width never issues a ZVT uop at all, so no real completion can
          // ever settle its E2-accepted tag. Reject it here on its own
          // settlement beat: the engine's reject returns exactly that lane's
          // tag to the settle tracker (never a Context-wide clear), and the
          // Context fails stop. A misaligned seed must not update the seed
          // table either: the physical tile was never written. Seed methods
          // that address a tile through TSS (vtmv.t.v/vtle) and MAC tiles are
          // NOT covered: their chain/settle semantics belong to the sealed
          // chain contract, not this encoding rule.
          if (!rej && (cls == VME_OP_TILE_SEED) &&
              (mode_check_seed_kind_i[i] == 2'd1)) begin
            automatic logic mtd_align_ok;
            // eew_mt from {sew, mtwiden} per rvv_backend_decode_unit_ari.sv
            // (VTZERO arm): EEW16 requires tile[0]==0, EEW32 requires
            // tile[1:0]==0; EEW8 sets no mtd alignment rule.
            mtd_align_ok = 1'b1;
            unique case ({mode_check_state_i[i].sew, mode_check_state_i[i].mtwiden})
              {SEW8, 2'd1}: mtd_align_ok = 1'b1;
              {SEW8, 2'd2}, {SEW16, 2'd1}: mtd_align_ok = ~tidx[0];
              {SEW8, 2'd3}, {SEW16, 2'd2}, {SEW32, 2'd1}: mtd_align_ok = ~|tidx[1:0];
              default: mtd_align_ok = 1'b1;
            endcase
            if (!mtd_align_ok) begin
              rej   = 1'b1;
              fcode = PFLT_FIELD_BOUND_VIOL;
            end
          end

          // 4c. Post-FINAL accumulate / drain whitelist checks on tile ops (F7)
          if (!rej) begin
            if ((cls == VME_OP_TILE_SEED || cls == VME_OP_TILE_MAC || cls == VME_OP_TILE_DISCARD) &&
                tile_in_finalized) begin
              rej   = 1'b1;
              fcode = PFLT_ACCUMULATE_AFTER_FINAL;
            end else if (in_final_drain) begin
              if (cls == VME_OP_TILE_DRAIN_MV) begin
                if (!pol.drain_whitelist[DRAIN_BIT_VTMV_VT]) begin
                  rej   = 1'b1;
                  fcode = PFLT_DRAIN_WHITELIST_VIOL;
                end else begin
                  lane_drain_op[i] = 1'b1;
                end
              end else begin
                rej   = 1'b1;
                fcode = (cls == VME_OP_TILE_MAC) ? PFLT_ACCUMULATE_AFTER_FINAL
                                                 : PFLT_DRAIN_WHITELIST_VIOL;
              end
            end
          end

          // 4d. Seed tracking (`vtzero`/`vtmv.t.v`/`vtle`) & `vtdiscard`
          if (!rej) begin
            if (cls == VME_OP_TILE_SEED) begin
              work_seeded[c] = work_seeded[c] | tbit;
            end else if (cls == VME_OP_TILE_DISCARD) begin
              work_seeded[c] = 16'd0;
            end
          end

          // 4e. Chain declaration execution on `VME_OP_TILE_MAC` (vtfmm/vtxmm)
          if (!rej && (cls == VME_OP_TILE_MAC)) begin
            if (!lane_decl_q[i].valid || !is_chain_decl_kind(lane_decl_q[i].kind)) begin
              rej   = 1'b1;
              fcode = PFLT_CONSUME_WITHOUT_PENDING;
            end else begin
              find_chain(pol, lane_decl_q[i].chain_id, c_found, c_idx);
              if (!c_found) begin
                rej   = 1'b1;
                fcode = PFLT_UNKNOWN_CHAIN_ID;
              end else if ((pol.chains[c_idx].dst_tile_mask & tbit) == 16'd0) begin
                rej   = 1'b1;
                fcode = PFLT_TARGET_CLASS_MISMATCH;
              end else begin
                unique case (lane_decl_q[i].kind)
                  PDECL_CHAIN_FIRST: begin
                    if (work_chain[c][c_idx] != CHAIN_ST_IDLE) begin
                      rej   = 1'b1;
                      fcode = (work_chain[c][c_idx] == CHAIN_ST_FINALIZED)
                              ? PFLT_ACCUMULATE_AFTER_FINAL : PFLT_DUPLICATE_FIRST;
                    end else if ((work_seeded[c] & pol.chains[c_idx].dst_tile_mask) !=
                                 pol.chains[c_idx].dst_tile_mask) begin
                      rej   = 1'b1;
                      fcode = PFLT_UNSEEDED_DST_TILE;
                    end else begin
                      work_chain[c][c_idx] = CHAIN_ST_OPEN;
                      lane_chain_first[i]  = 1'b1;
                    end
                  end
                  PDECL_CHAIN_CONTINUE: begin
                    if (work_chain[c][c_idx] == CHAIN_ST_IDLE) begin
                      rej   = 1'b1;
                      fcode = PFLT_CONTINUE_WITHOUT_FIRST;
                    end else if (work_chain[c][c_idx] == CHAIN_ST_FINALIZED) begin
                      rej   = 1'b1;
                      fcode = PFLT_ACCUMULATE_AFTER_FINAL;
                    end else begin
                      lane_chain_cont[i] = 1'b1;
                    end
                  end
                  PDECL_CHAIN_FINAL: begin
                    if (work_chain[c][c_idx] == CHAIN_ST_IDLE) begin
                      rej   = 1'b1;
                      fcode = PFLT_FINAL_WITHOUT_FIRST;
                    end else if (work_chain[c][c_idx] == CHAIN_ST_FINALIZED) begin
                      rej   = 1'b1;
                      fcode = PFLT_ACCUMULATE_AFTER_FINAL;
                    end else begin
                      work_chain[c][c_idx] = CHAIN_ST_FINALIZED;
                      lane_chain_final[i]  = 1'b1;
                    end
                  end
                  PDECL_CHAIN_FIRST_FINAL: begin
                    if (work_chain[c][c_idx] != CHAIN_ST_IDLE) begin
                      rej   = 1'b1;
                      fcode = (work_chain[c][c_idx] == CHAIN_ST_FINALIZED)
                              ? PFLT_ACCUMULATE_AFTER_FINAL : PFLT_DUPLICATE_FIRST;
                    end else if ((work_seeded[c] & pol.chains[c_idx].dst_tile_mask) !=
                                 pol.chains[c_idx].dst_tile_mask) begin
                      rej   = 1'b1;
                      fcode = PFLT_UNSEEDED_DST_TILE;
                    end else begin
                      work_chain[c][c_idx] = CHAIN_ST_FINALIZED;
                      lane_chain_sff[i]    = 1'b1;
                    end
                  end
                  default: begin
                    rej   = 1'b1;
                    fcode = PFLT_UNKNOWN_KIND;
                  end
                endcase
              end
            end
          end
        end

        // 5. Post-FINAL drain whitelist check on non-tile vector instructions
        if (!rej && !is_tile_class(cls) && in_final_drain &&
            (cls != VME_OP_MSET) && (cls != VME_OP_MSET_DIM) && (cls != VME_OP_VSET)) begin
          if ((cls == VME_OP_VEC_NARROW) && pol.drain_whitelist[DRAIN_BIT_VFNCVTBF16]) begin
            lane_drain_op[i] = 1'b1;
          end else if ((cls == VME_OP_VEC_STORE16) && pol.drain_whitelist[DRAIN_BIT_VSE16]) begin
            lane_drain_op[i] = 1'b1;
          end else begin
            rej   = 1'b1;
            fcode = PFLT_DRAIN_WHITELIST_VIOL;
          end
        end
      end

      lane_reject[i]     = rej;
      lane_fault_code[i] = fcode;
      if (rej && !ctx_lane_fault_valid[c]) begin
        ctx_lane_fault_valid[c] = 1'b1;
        ctx_lane_fault_code[c]  = fcode;
      end
    end : lane_eval

    // ---- Non-lane protocol faults per Context (F2/F4/F5/F6/F7 + lease fold) ----
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      async_fault_valid[c] = 1'b0;
      async_fault_code[c]  = PFLT_NONE;

      if (ctx_task_exit_i[c]) begin
        if ((lease_phase_i[c] == PHASE_ACTIVE) || (lease_phase_i[c] == PHASE_GRANTED) ||
            (lease_phase_i[c] == PHASE_PARKED)) begin
          async_fault_valid[c] = 1'b1;
          async_fault_code[c]  = PFLT_EXIT_WITHOUT_END;
        end else if (lease_phase_i[c] == PHASE_END_DRAIN) begin
          async_fault_valid[c] = 1'b1;
          async_fault_code[c]  = PFLT_EXIT_BEFORE_REGION_DONE;
        end
      end

      if (!async_fault_valid[c] && end_accept_i[c] && ctx_open_chain_any_o[c]) begin
        async_fault_valid[c] = 1'b1;
        async_fault_code[c]  = PFLT_END_WITH_OPEN_CHAIN;
      end

      if (!async_fault_valid[c] && e2_parked_accept_err_i[c]) begin
        async_fault_valid[c] = 1'b1;
        async_fault_code[c]  = PFLT_ACCEPTED_WHILE_PARKED;
      end

      if (!async_fault_valid[c] && decl_wr_valid_i[c]) begin
        if ((decl_wr_kind_i[c] == PDECL_NONE) || (decl_wr_kind_i[c] == PDECL_UNKNOWN)) begin
          async_fault_valid[c] = 1'b1;
          async_fault_code[c]  = PFLT_UNKNOWN_KIND;
        end else if (pend_valid_q[c]) begin
          async_fault_valid[c] = 1'b1;
          async_fault_code[c]  = PFLT_ARMED_CONFLICT;
        end else if ((decl_wr_kind_i[c] == PDECL_REGION_START) &&
                     (lease_phase_i[c] == PHASE_ACTIVE || lease_phase_i[c] == PHASE_PARKED ||
                      lease_phase_i[c] == PHASE_GRANTED || lease_phase_i[c] == PHASE_END_DRAIN)) begin
          async_fault_valid[c] = 1'b1;
          async_fault_code[c]  = PFLT_NESTED_START;
        end
      end

      if (!async_fault_valid[c] && lease_fault_valid_i[c] &&
          (map_lease_fault(lease_fault_code_i[c]) != PFLT_NONE)) begin
        async_fault_valid[c] = 1'b1;
        async_fault_code[c]  = map_lease_fault(lease_fault_code_i[c]);
      end
    end

    mode_policy_reject_o = lane_reject;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      ctx_fault_pulse_o[c] = !failed_q[c] && (ctx_lane_fault_valid[c] || async_fault_valid[c]);
    end
  end

  // ---------------------------------------------------------------------------
  // Sequential state update (E2 pending consume, settlement commit, A7 PMU)
  // ---------------------------------------------------------------------------
  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        ctx_gen_q[c]      <= '0;
        mode_state_q[c]   <= MODE_ST_NONE;
        tile_seeded_q[c]  <= 16'd0;
        chain_state_q[c]  <= '0;
        end_accepted_q[c] <= 1'b0;
        failed_q[c]       <= 1'b0;
        fault_code_q[c]   <= PFLT_NONE;
        fault_group_q[c]  <= FGRP_NONE;
        pend_valid_q[c]   <= 1'b0;
        pend_kind_q[c]    <= PDECL_NONE;
        pend_cid_q[c]     <= 8'd0;
        pend_gen_q[c]     <= '0;
      end
      for (int i = 0; i < N; i++) begin
        lane_decl_q[i] <= '0;
      end
      pmu_mode_check_cnt_o      <= '0;
      pmu_mode_trans_cnt_o      <= '0;
      pmu_mode_restore_cnt_o    <= '0;
      pmu_mode_reject_cnt_o     <= '0;
      pmu_chain_first_cnt_o     <= '0;
      pmu_chain_continue_cnt_o  <= '0;
      pmu_chain_final_cnt_o     <= '0;
      pmu_chain_single_ff_cnt_o <= '0;
      pmu_drain_op_cnt_o        <= '0;
      pmu_fault_group_cnt_o     <= '0;
      pmu_redirect_sticky_cnt_o <= '0;
    end else begin : seq_update
      automatic logic [CONTEXT_COUNT-1:0] e2_consumed_ctx;
      automatic logic [CONTEXT_COUNT-1:0] new_region_start_ctx;
      automatic logic [COUNTER_BITS-1:0]  add_mchk, add_mtrans, add_mrest, add_mrej;
      automatic logic [COUNTER_BITS-1:0]  add_cfirst, add_ccont, add_cfin, add_csff, add_drain;
      automatic logic [COUNTER_BITS-1:0]  add_redir;
      automatic logic [7:0][COUNTER_BITS-1:0] add_fgrp;
      e2_consumed_ctx      = '0;
      new_region_start_ctx = '0;
      add_mchk = '0; add_mtrans = '0; add_mrest = '0; add_mrej = '0;
      add_cfirst = '0; add_ccont = '0; add_cfin = '0; add_csff = '0; add_drain = '0;
      add_redir = '0;
      add_fgrp  = '0;

      // ---- 1. E2 accept beat -> pipeline declaration to Settlement stage ----
      for (int i = 0; i < N; i++) begin
        lane_decl_q[i] <= '0;
        if (e2_accept_valid_i[i]) begin : e2_lane
          automatic int c;
          automatic logic [3:0] e2_cls;
          c      = (CONTEXT_COUNT == 1 || 32'(e2_accept_ctx_i[i]) >= CONTEXT_COUNT)
                   ? 0 : int'(e2_accept_ctx_i[i]);
          e2_cls = e2_accept_op_class_i[i];
          if (e2_accept_is_tile_i[i] && pend_valid_q[c] && !e2_consumed_ctx[c] &&
              !ctx_redirect_i[c] && !ctx_reset_i[c] && (ctx_gen_i[c] == pend_gen_q[c])) begin
            automatic logic [5:0] e2_err;
            e2_err = PFLT_NONE;
            if (pend_kind_q[c] == PDECL_REGION_START) begin
              if (lease_phase_i[c] == PHASE_PARKED)
                e2_err = PFLT_ACCEPTED_WHILE_PARKED;
              else if ((lease_phase_i[c] != PHASE_GRANTED) && !e1_grant_i[c])
                e2_err = PFLT_ACCEPTED_WITHOUT_GRANT;
              else if ((e2_cls != VME_OP_TILE_SEED) && (e2_cls != VME_OP_TILE_MAC))
                e2_err = PFLT_TARGET_CLASS_MISMATCH;
              else
                new_region_start_ctx[c] = 1'b1;
            end else if (is_chain_decl_kind(pend_kind_q[c])) begin
              if (e2_cls != VME_OP_TILE_MAC)
                e2_err = PFLT_TARGET_CLASS_MISMATCH;
            end
            lane_decl_q[i].valid    <= 1'b1;
            lane_decl_q[i].kind     <= pend_kind_q[c];
            lane_decl_q[i].chain_id <= pend_cid_q[c];
            lane_decl_q[i].e2_err   <= e2_err;
            e2_consumed_ctx[c]       = 1'b1;
          end
        end : e2_lane
      end

      // ---- 2. Accumulate A7 counters from Settlement stage ----
      for (int i = 0; i < N; i++) begin
        if (mode_check_inst_valid_i[i]) begin
          if (lane_mode_check[i]) add_mchk = add_mchk + 32'd1;
          if (lane_reject[i])     add_mrej = add_mrej + 32'd1;
          if (mode_check_settle_fire_i[i] && !lane_reject[i]) begin
            if (lane_mode_trans[i])   add_mtrans = add_mtrans + 32'd1;
            if (lane_mode_restore[i]) add_mrest  = add_mrest + 32'd1;
            if (lane_chain_first[i])  add_cfirst = add_cfirst + 32'd1;
            if (lane_chain_cont[i])   add_ccont  = add_ccont + 32'd1;
            if (lane_chain_final[i])  add_cfin   = add_cfin + 32'd1;
            if (lane_chain_sff[i])    add_csff   = add_csff + 32'd1;
            if (lane_drain_op[i])     add_drain  = add_drain + 32'd1;
          end
        end
      end

      // ---- 3. Per-Context state commit & fail-stop latching ----
      for (int c = 0; c < CONTEXT_COUNT; c++) begin : ctx_commit
        automatic logic any_settled_c;
        any_settled_c = 1'b0;
        for (int i = 0; i < N; i++) begin
          automatic int lc;
          lc = (CONTEXT_COUNT == 1 || 32'(mode_check_ctx_i[i]) >= CONTEXT_COUNT)
               ? 0 : int'(mode_check_ctx_i[i]);
          if ((lc == c) && mode_check_settle_fire_i[i] && !lane_reject[i])
            any_settled_c = 1'b1;
        end

        if (ctx_reset_i[c] || (ctx_gen_i[c] != ctx_gen_q[c])) begin
          ctx_gen_q[c]      <= ctx_gen_i[c];
          mode_state_q[c]   <= MODE_ST_NONE;
          tile_seeded_q[c]  <= 16'd0;
          chain_state_q[c]  <= '0;
          end_accepted_q[c] <= 1'b0;
          failed_q[c]       <= 1'b0;
          fault_code_q[c]   <= PFLT_NONE;
          fault_group_q[c]  <= FGRP_NONE;
          pend_valid_q[c]   <= 1'b0;
          pend_kind_q[c]    <= PDECL_NONE;
          pend_cid_q[c]     <= 8'd0;
          pend_gen_q[c]     <= ctx_gen_i[c];
        end else begin
          if (any_settled_c) begin
            mode_state_q[c]  <= work_mode[c];
            tile_seeded_q[c] <= work_seeded[c];
            chain_state_q[c] <= work_chain[c];
          end

          if (new_region_start_ctx[c]) begin
            end_accepted_q[c] <= 1'b0;
            tile_seeded_q[c]  <= 16'd0;
            chain_state_q[c]  <= '0;
          end

          if (end_accept_i[c] && !ctx_open_chain_any_o[c] && !failed_q[c]) begin
            end_accepted_q[c] <= 1'b1;
          end

          if (ctx_redirect_i[c]) begin
            if (pend_valid_q[c]) begin
              add_redir = add_redir + 32'd1;
              add_fgrp[FGRP_F5 - 1] = add_fgrp[FGRP_F5 - 1] + 32'd1;
            end
            pend_valid_q[c] <= 1'b0;
            pend_kind_q[c]  <= PDECL_NONE;
          end else if (ctx_cancel_i[c]) begin
            pend_valid_q[c] <= 1'b0;
            pend_kind_q[c]  <= PDECL_NONE;
          end else if (e2_consumed_ctx[c]) begin
            pend_valid_q[c] <= 1'b0;
            pend_kind_q[c]  <= PDECL_NONE;
          end else if (decl_wr_valid_i[c] && !pend_valid_q[c] && !failed_q[c] &&
                       (decl_wr_kind_i[c] != PDECL_NONE) && (decl_wr_kind_i[c] != PDECL_UNKNOWN) &&
                       !async_fault_valid[c]) begin
            if (decl_wr_kind_i[c] != PDECL_REGION_END) begin
              pend_valid_q[c] <= 1'b1;
              pend_kind_q[c]  <= decl_wr_kind_i[c];
              pend_cid_q[c]   <= decl_wr_chain_id_i[c];
              pend_gen_q[c]   <= ctx_gen_i[c];
            end
          end

          if (ctx_lane_fault_valid[c] || async_fault_valid[c]) begin
            automatic logic [5:0] fc;
            automatic logic [3:0] fg;
            fc = ctx_lane_fault_valid[c] ? ctx_lane_fault_code[c] : async_fault_code[c];
            fg = pflt_group(fc);
            if (!failed_q[c]) begin
              failed_q[c]      <= 1'b1;
              fault_code_q[c]  <= fc;
              fault_group_q[c] <= fg;
              pend_valid_q[c]  <= 1'b0;
              if ((fg >= FGRP_F1) && (fg <= FGRP_F8)) begin
                add_fgrp[fg - 1] = add_fgrp[fg - 1] + 32'd1;
              end
            end
          end
        end
      end : ctx_commit

      pmu_mode_check_cnt_o      <= pmu_mode_check_cnt_o      + add_mchk;
      pmu_mode_trans_cnt_o      <= pmu_mode_trans_cnt_o      + add_mtrans;
      pmu_mode_restore_cnt_o    <= pmu_mode_restore_cnt_o    + add_mrest;
      pmu_mode_reject_cnt_o     <= pmu_mode_reject_cnt_o     + add_mrej;
      pmu_chain_first_cnt_o     <= pmu_chain_first_cnt_o     + add_cfirst;
      pmu_chain_continue_cnt_o  <= pmu_chain_continue_cnt_o  + add_ccont;
      pmu_chain_final_cnt_o     <= pmu_chain_final_cnt_o     + add_cfin;
      pmu_chain_single_ff_cnt_o <= pmu_chain_single_ff_cnt_o + add_csff;
      pmu_drain_op_cnt_o        <= pmu_drain_op_cnt_o        + add_drain;
      pmu_redirect_sticky_cnt_o <= pmu_redirect_sticky_cnt_o + add_redir;
      for (int g = 0; g < 8; g++) begin
        pmu_fault_group_cnt_o[g] <= pmu_fault_group_cnt_o[g] + add_fgrp[g];
      end
    end : seq_update
  end

endmodule
