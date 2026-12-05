// vme_policy_store.sv — C045 (W3-03) Per-program-slot VME sealed policy store.
//
// Stores the sealed per-kernel policy for each resident program slot:
//   * Mode table (enabled + registered-disabled entries, table-driven, NOT a
//     global whitelist — reference, tail, and future C048 templates each load
//     their own sealed table)
//   * Transition matrix (from_state -> to_state, restore flag for CLEARED->mode)
//   * Chain descriptor table (chain_id <-> dst mt group + allowed steps/seed)
//   * Post-FINAL drain instruction whitelist (default: vtmv.v.t, vfncvtbf16, vse16)
//   * Wait / completion event whitelist
//
// Lifecycle is strictly coupled to C039 `install_service` + C040e `program_bridge`:
//   1. Trusted Loader/transport streams deterministic 64-bit policy setup words
//      (produced by `pipeline_validator/package/vme_policy.py`) tagged with the
//      full program identity {program_id, version, package_hash, program_epoch,
//      slot_addr} into the staging table. Hardware re-validates static bounds
//      (tm<=16, tk<=tk_max, disabled INT8 mtwiden==3 never enabled, CLEARED->mode
//      must carry restore=1, non-zero chain dst mask) on ingest.
//   2. A staged policy is NEVER activated until `install_service` verifies the
//      real ELF text SHA-256, commits to C030 `l1_program_port`, emits
//      PROGRAM_INSTALL_ACK (published by `program_bridge.slot_ident_*`), AND
//      receives PROGRAM_READY (`is_resident_i[s] && is_ready_i[s]`).
//   3. Invalidating a slot (`!is_resident_i[s]` or `!is_ready_i[s]`) immediately
//      deactivates that slot's policy (fail-closed) on the same cycle.
`timescale 1ns/1ps

package vme_policy_pkg;
  localparam int unsigned POL_MAX_MODES  = 8;
  localparam int unsigned POL_MAX_CHAINS = 8;
  localparam int unsigned POL_MAX_TILES  = 16;
  localparam int unsigned POL_NUM_STATES = POL_MAX_MODES + 2; // 0=NONE, 1=CLEARED, 2..9=modes

  // Mode FSM states
  localparam logic [3:0] MODE_ST_NONE    = 4'd0;
  localparam logic [3:0] MODE_ST_CLEARED = 4'd1;
  localparam logic [3:0] MODE_ST_BASE    = 4'd2;

  // 64-bit policy setup word opcodes (mirrors pipeline_validator/package/vme_policy.py)
  localparam logic [7:0] POL_OP_HEADER = 8'h01;
  localparam logic [7:0] POL_OP_MODE   = 8'h02;
  localparam logic [7:0] POL_OP_TRANS  = 8'h03;
  localparam logic [7:0] POL_OP_CHAIN  = 8'h04;
  localparam logic [7:0] POL_OP_COMMIT = 8'h05;

  // Instruction classes exported by RvvFrontEnd.sv classify_vme_op (0302 patch)
  localparam logic [3:0] VME_OP_NONE          = 4'd0;
  localparam logic [3:0] VME_OP_VSET          = 4'd1;
  localparam logic [3:0] VME_OP_MSET          = 4'd2;
  localparam logic [3:0] VME_OP_MSET_DIM      = 4'd3;
  localparam logic [3:0] VME_OP_TILE_SEED     = 4'd4;
  localparam logic [3:0] VME_OP_TILE_MAC      = 4'd5;
  localparam logic [3:0] VME_OP_TILE_DRAIN_MV = 4'd6;
  localparam logic [3:0] VME_OP_TILE_STORE    = 4'd7;
  localparam logic [3:0] VME_OP_TILE_DISCARD  = 4'd8;
  localparam logic [3:0] VME_OP_VEC_NARROW    = 4'd9;
  localparam logic [3:0] VME_OP_VEC_STORE16   = 4'd10;
  localparam logic [3:0] VME_OP_VEC_OTHER     = 4'd11;

  // Post-FINAL drain whitelist bit positions
  localparam int unsigned DRAIN_BIT_VTMV_VT    = 0;
  localparam int unsigned DRAIN_BIT_VFNCVTBF16 = 1;
  localparam int unsigned DRAIN_BIT_VSE16      = 2;

  // Seed method bit positions
  localparam int unsigned SEED_BIT_VTZERO  = 0;
  localparam int unsigned SEED_BIT_VTMV_TV = 1;
  localparam int unsigned SEED_BIT_VTLE    = 2;

  // Declaration kinds (extends C044 vme_region_pkg with single-step FIRST|FINAL = 6)
  localparam logic [2:0] PDECL_NONE              = 3'd0;
  localparam logic [2:0] PDECL_REGION_START      = 3'd1;
  localparam logic [2:0] PDECL_REGION_END        = 3'd2;
  localparam logic [2:0] PDECL_CHAIN_FIRST       = 3'd3;
  localparam logic [2:0] PDECL_CHAIN_CONTINUE    = 3'd4;
  localparam logic [2:0] PDECL_CHAIN_FINAL       = 3'd5;
  localparam logic [2:0] PDECL_CHAIN_FIRST_FINAL = 3'd6;
  localparam logic [2:0] PDECL_UNKNOWN           = 3'd7;

  // Chain lifecycle states
  localparam logic [1:0] CHAIN_ST_IDLE      = 2'd0;
  localparam logic [1:0] CHAIN_ST_OPEN      = 2'd1;
  localparam logic [1:0] CHAIN_ST_FINALIZED = 2'd2;

  // Protocol fault groups F1..F8 (W3_RVV_VME_Plan.md App B.5)
  localparam logic [3:0] FGRP_NONE = 4'd0;
  localparam logic [3:0] FGRP_F1   = 4'd1;
  localparam logic [3:0] FGRP_F2   = 4'd2;
  localparam logic [3:0] FGRP_F3   = 4'd3;
  localparam logic [3:0] FGRP_F4   = 4'd4;
  localparam logic [3:0] FGRP_F5   = 4'd5;
  localparam logic [3:0] FGRP_F6   = 4'd6;
  localparam logic [3:0] FGRP_F7   = 4'd7;
  localparam logic [3:0] FGRP_F8   = 4'd8;

  // Detailed coded protocol fault IDs (declaration/sequence/mode faults ONLY —
  // never arithmetic overflow/underflow/NaN/inexact)
  localparam logic [5:0] PFLT_NONE                         = 6'd0;
  // F1
  localparam logic [5:0] PFLT_TOUCH_WITHOUT_BINDING        = 6'd1;
  // F2
  localparam logic [5:0] PFLT_ARMED_CONFLICT               = 6'd2;
  localparam logic [5:0] PFLT_NESTED_START                 = 6'd3;
  // F3
  localparam logic [5:0] PFLT_TOUCH_AFTER_END              = 6'd4;
  localparam logic [5:0] PFLT_ORDERING_VIOL                = 6'd5;
  // F4
  localparam logic [5:0] PFLT_EXIT_WITHOUT_END             = 6'd6;
  localparam logic [5:0] PFLT_EXIT_BEFORE_REGION_DONE      = 6'd7;
  // F5
  localparam logic [5:0] PFLT_REDIRECT_BETWEEN_DECL_TARGET = 6'd8;
  localparam logic [5:0] PFLT_STALE_GENERATION             = 6'd9;
  localparam logic [5:0] PFLT_ACCEPTED_WHILE_PARKED        = 6'd10;
  localparam logic [5:0] PFLT_ACCEPTED_WITHOUT_GRANT       = 6'd11;
  // F6
  localparam logic [5:0] PFLT_TARGET_CLASS_MISMATCH        = 6'd12;
  localparam logic [5:0] PFLT_UNKNOWN_KIND                 = 6'd13;
  localparam logic [5:0] PFLT_CONSUME_WITHOUT_PENDING      = 6'd14;
  // F7
  localparam logic [5:0] PFLT_DUPLICATE_FIRST              = 6'd15;
  localparam logic [5:0] PFLT_CONTINUE_WITHOUT_FIRST       = 6'd16;
  localparam logic [5:0] PFLT_FINAL_WITHOUT_FIRST          = 6'd17;
  localparam logic [5:0] PFLT_ACCUMULATE_AFTER_FINAL       = 6'd18;
  localparam logic [5:0] PFLT_END_WITH_OPEN_CHAIN          = 6'd19;
  localparam logic [5:0] PFLT_UNSEEDED_DST_TILE            = 6'd20;
  localparam logic [5:0] PFLT_DRAIN_WHITELIST_VIOL         = 6'd21;
  localparam logic [5:0] PFLT_UNKNOWN_CHAIN_ID             = 6'd22;
  // F8
  localparam logic [5:0] PFLT_MODE_NOT_IN_TABLE            = 6'd23;
  localparam logic [5:0] PFLT_TRANSITION_NOT_IN_TABLE      = 6'd24;
  localparam logic [5:0] PFLT_MISSING_RESTORE_PREAMBLE     = 6'd25;
  localparam logic [5:0] PFLT_VSET_INSIDE_ASM_BLOCK        = 6'd26;
  localparam logic [5:0] PFLT_DISABLED_MODE                = 6'd27;
  localparam logic [5:0] PFLT_FIELD_BOUND_VIOL             = 6'd28;
  localparam logic [5:0] PFLT_FRM_ILLEGAL                  = 6'd29;
  localparam logic [5:0] PFLT_NARROW_ILLEGAL_FRM           = 6'd30;
  localparam logic [5:0] PFLT_SLOT_NOT_RESIDENT            = 6'd31;
  localparam logic [5:0] PFLT_MT_UNCONFIGURED              = 6'd32;

  typedef struct packed {
    logic        valid;
    logic        enabled;
    logic [8:0]  vtype;
    logic [23:0] mtype;
  } pol_mode_entry_t;

  typedef struct packed {
    logic        valid;
    logic [7:0]  chain_id;
    logic [15:0] dst_tile_mask;
    logic        allow_first;
    logic        allow_continue;
    logic        allow_final;
    logic        allow_single_ff;
    logic [3:0]  seed_mask;
  } pol_chain_entry_t;

  typedef struct packed {
    logic                                                      valid;
    logic                                                      is_vme;
    logic                                                      allow_interblock_vset;
    logic [3:0]                                                mode_count;
    logic [3:0]                                                chain_count;
    logic [7:0]                                                drain_whitelist;
    logic [15:0]                                               wait_event_mask;
    logic [7:0]                                                seed_method_mask;
    pol_mode_entry_t  [POL_MAX_MODES-1:0]                      modes;
    logic             [POL_NUM_STATES-1:0][POL_NUM_STATES-1:0] trans_allowed;
    logic             [POL_NUM_STATES-1:0][POL_NUM_STATES-1:0] trans_restore;
    pol_chain_entry_t [POL_MAX_CHAINS-1:0]                     chains;
  } slot_policy_t;

  function automatic logic [3:0] pflt_group(input logic [5:0] code);
    unique case (code)
      PFLT_TOUCH_WITHOUT_BINDING:        return FGRP_F1;
      PFLT_ARMED_CONFLICT,
      PFLT_NESTED_START:                 return FGRP_F2;
      PFLT_TOUCH_AFTER_END,
      PFLT_ORDERING_VIOL:                return FGRP_F3;
      PFLT_EXIT_WITHOUT_END,
      PFLT_EXIT_BEFORE_REGION_DONE:      return FGRP_F4;
      PFLT_REDIRECT_BETWEEN_DECL_TARGET,
      PFLT_STALE_GENERATION,
      PFLT_ACCEPTED_WHILE_PARKED,
      PFLT_ACCEPTED_WITHOUT_GRANT:       return FGRP_F5;
      PFLT_TARGET_CLASS_MISMATCH,
      PFLT_UNKNOWN_KIND,
      PFLT_CONSUME_WITHOUT_PENDING:      return FGRP_F6;
      PFLT_DUPLICATE_FIRST,
      PFLT_CONTINUE_WITHOUT_FIRST,
      PFLT_FINAL_WITHOUT_FIRST,
      PFLT_ACCUMULATE_AFTER_FINAL,
      PFLT_END_WITH_OPEN_CHAIN,
      PFLT_UNSEEDED_DST_TILE,
      PFLT_DRAIN_WHITELIST_VIOL,
      PFLT_UNKNOWN_CHAIN_ID:             return FGRP_F7;
      PFLT_MODE_NOT_IN_TABLE,
      PFLT_TRANSITION_NOT_IN_TABLE,
      PFLT_MISSING_RESTORE_PREAMBLE,
      PFLT_VSET_INSIDE_ASM_BLOCK,
      PFLT_DISABLED_MODE,
      PFLT_FIELD_BOUND_VIOL,
      PFLT_FRM_ILLEGAL,
      PFLT_NARROW_ILLEGAL_FRM,
      PFLT_SLOT_NOT_RESIDENT,
      PFLT_MT_UNCONFIGURED:              return FGRP_F8;
      default:                           return FGRP_NONE;
    endcase
  endfunction
endpackage

module vme_policy_store
  import vme_policy_pkg::*;
#(
  parameter int unsigned SLOTS         = 2,
  parameter int unsigned SETUP_SLOTS   = 8,
  parameter int unsigned CONTEXT_COUNT = 2,
  parameter int unsigned SLOT_W        = (SLOTS <= 1) ? 1 : $clog2(SLOTS)
) (
  input  logic                                   clk_i,
  input  logic                                   rst_ni,

  // ---- Trusted Loader -> Transport policy setup stream ----
  // Tagged with the exact C039 install_service program identity.
  input  logic                                   policy_load_valid_i,
  output logic                                   policy_load_ready_o,
  input  logic [63:0]                            load_program_id_i,
  input  logic [63:0]                            load_version_i,
  input  logic [255:0]                           load_package_hash_i,
  input  logic [63:0]                            load_program_epoch_i,
  input  logic [63:0]                            load_slot_addr_i,
  input  logic [63:0]                            policy_load_word_i,

  // ---- C039 install_service + C040e program_bridge residency authority ----
  // Policy activation requires BOTH install_service ready AND program_bridge
  // INSTALL_ACK-verified slot identity matching a committed staged policy.
  input  logic [SLOTS-1:0]                       is_resident_i,
  input  logic [SLOTS-1:0]                       is_ready_i,
  input  logic [SLOTS-1:0]                       is_slot_valid_i,
  input  logic [SLOTS-1:0]                       slot_ident_valid_i,
  input  logic [SLOTS*64-1:0]                    slot_ident_pid_i,
  input  logic [SLOTS*64-1:0]                    slot_ident_ver_i,
  input  logic [SLOTS*256-1:0]                   slot_ident_hash_i,
  input  logic [SLOTS*64-1:0]                    slot_ident_epoch_i,
  input  logic [SLOTS*64-1:0]                    slot_ident_addr_i,

  // ---- Per-Context active program slot selection ----
  input  logic [CONTEXT_COUNT-1:0]               ctx_slot_valid_i,
  input  logic [CONTEXT_COUNT-1:0][SLOT_W-1:0]   ctx_slot_i,
  output slot_policy_t                           ctx_policy_o [CONTEXT_COUNT],

  // ---- Observability & consumer exports (C046 drain/wait, OBS/PMU) ----
  output logic [SLOTS-1:0]                       slot_policy_active_o,
  output logic [SLOTS-1:0]                       slot_is_vme_o,
  output logic [SLOTS-1:0][7:0]                  slot_drain_wl_o,
  output logic [SLOTS-1:0][15:0]                 slot_wait_ev_mask_o,
  output logic                                   policy_load_fault_o,
  // Per-slot DIAGNOSTIC LEVEL, not a fault: high while a live, ready,
  // identity-valid install has neither an active policy nor a complete
  // staged policy for its exact identity. NORMAL for scalar/RVV slots (the
  // v2 path carries no policy at all); a VME slot in this state is held at
  // the launch gate and otherwise rejected at its first VME op. Never OR
  // this into a task/engine fault output.
  output logic [SLOTS-1:0]                       policy_missing_fault_o,
  output logic [31:0]                            pmu_policy_install_cnt_o,
  output logic [31:0]                            pmu_policy_invalidate_cnt_o
);

  localparam int unsigned SU_W = (SETUP_SLOTS <= 1) ? 1 : $clog2(SETUP_SLOTS);

  // Staging table (keyed by full {pid, ver, hash, epoch, slot_addr})
  logic         st_valid    [SETUP_SLOTS];
  logic         st_ready    [SETUP_SLOTS];
  logic         st_poisoned [SETUP_SLOTS];
  logic [63:0]  st_pid      [SETUP_SLOTS];
  logic [63:0]  st_ver      [SETUP_SLOTS];
  logic [255:0] st_hash     [SETUP_SLOTS];
  logic [63:0]  st_epoch    [SETUP_SLOTS];
  logic [63:0]  st_addr     [SETUP_SLOTS];
  slot_policy_t st_pol      [SETUP_SLOTS];

  // Active per-program-slot policy table (bound only upon real C039 commit)
  slot_policy_t active_pol_q  [SLOTS];
  logic [63:0]  active_pid_q  [SLOTS];
  logic [63:0]  active_ver_q  [SLOTS];
  logic [255:0] active_hash_q [SLOTS];
  logic [63:0]  active_ep_q   [SLOTS];
  logic [63:0]  active_addr_q [SLOTS];

  function automatic int find_staged(
    input logic [63:0]  p,
    input logic [63:0]  v,
    input logic [255:0] h,
    input logic [63:0]  e,
    input logic [63:0]  a
  );
    int r;
    r = SETUP_SLOTS;
    for (int i = 0; i < SETUP_SLOTS; i++) begin
      if (st_valid[i] && st_pid[i] == p && st_ver[i] == v &&
          st_hash[i] == h && st_epoch[i] == e && st_addr[i] == a && r == SETUP_SLOTS) begin
        r = i;
      end
    end
    return r;
  endfunction

  function automatic int find_free_staged();
    int r;
    r = SETUP_SLOTS;
    for (int i = 0; i < SETUP_SLOTS; i++) begin
      if (!st_valid[i] && r == SETUP_SLOTS) r = i;
    end
    return r;
  endfunction

  // Static hardware bound checker for POL_OP_MODE words
  function automatic logic mode_word_legal(input logic [63:0] w);
    logic [3:0]  midx;
    logic        en;
    logic [8:0]  vt;
    logic [23:0] mt;
    logic [13:0] tm;
    logic [2:0]  tk;
    logic [1:0]  mw;
    logic [2:0]  sew, lmul;
    logic [2:0]  kmax;
    midx = w[55:52];
    en   = w[51];
    vt   = w[50:42];
    mt   = w[23:0];
    tm   = mt[23:10];
    tk   = mt[7:5];
    mw   = mt[1:0];
    sew  = vt[5:3];
    lmul = vt[2:0];
    if (32'(midx) >= POL_MAX_MODES) return 1'b0;
    if (mt[9:8] != 2'b00 || mt[4:2] != 3'b000 || w[41:24] != 18'd0) return 1'b0;
    if (tm > 14'd16) return 1'b0;
    if (en && (mw == 2'd3)) return 1'b0;
    unique case (mw)
      2'd1: kmax = 3'd1;
      2'd2: kmax = 3'd2;
      2'd3: kmax = 3'd4;
      default: kmax = 3'd0;
    endcase
    if (mw != 2'd0 && tk > kmax) return 1'b0;
    if (en && mw != 2'd0) begin
      unique case (sew)
        3'd0: if (lmul != 3'd0) return 1'b0;
        3'd1: if (lmul != 3'd1) return 1'b0;
        3'd2: if (lmul != 3'd2) return 1'b0;
        default: return 1'b0;
      endcase
    end
    return 1'b1;
  endfunction

  int load_hit, load_idx;
  always_comb begin
    load_hit = find_staged(load_program_id_i, load_version_i,
                           load_package_hash_i, load_program_epoch_i, load_slot_addr_i);
    load_idx = (load_hit != SETUP_SLOTS) ? load_hit : find_free_staged();
    policy_load_ready_o = (load_idx != SETUP_SLOTS);
  end

  // Combinational per-slot residency gate & per-Context lookup
  always_comb begin
    for (int s = 0; s < SLOTS; s++) begin
      logic slot_live;
      slot_live = active_pol_q[s].valid && is_resident_i[s] && is_ready_i[s] &&
                  is_slot_valid_i[s] && slot_ident_valid_i[s] &&
                  (active_pid_q[s]  == slot_ident_pid_i[s*64 +: 64]) &&
                  (active_ver_q[s]  == slot_ident_ver_i[s*64 +: 64]) &&
                  (active_hash_q[s] == slot_ident_hash_i[s*256 +: 256]) &&
                  (active_ep_q[s]   == slot_ident_epoch_i[s*64 +: 64]) &&
                  // the fifth identity element, verified on the SAME edge the
                  // sequential sync compares it: without it a re-addressed
                  // install could read the previous occupant's active table
                  // for one beat (a stale policy under a new five-tuple).
                  (active_addr_q[s] == slot_ident_addr_i[s*64 +: 64]);
      slot_policy_active_o[s] = slot_live;
      slot_is_vme_o[s]        = slot_live && active_pol_q[s].is_vme;
      slot_drain_wl_o[s]      = slot_live ? active_pol_q[s].drain_whitelist : 8'd0;
      slot_wait_ev_mask_o[s]  = slot_live ? active_pol_q[s].wait_event_mask : 16'd0;
    end
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      ctx_policy_o[c] = '0;
      if (ctx_slot_valid_i[c] && (32'(ctx_slot_i[c]) < SLOTS)) begin
        int sl;
        sl = int'(ctx_slot_i[c]);
        if (slot_policy_active_o[sl]) begin
          ctx_policy_o[c] = active_pol_q[sl];
        end
      end
    end
  end

  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      for (int i = 0; i < SETUP_SLOTS; i++) begin
        st_valid[i]    <= 1'b0;
        st_ready[i]    <= 1'b0;
        st_poisoned[i] <= 1'b0;
        st_pid[i]      <= '0;
        st_ver[i]      <= '0;
        st_hash[i]     <= '0;
        st_epoch[i]    <= '0;
        st_addr[i]     <= '0;
        st_pol[i]      <= '0;
      end
      for (int s = 0; s < SLOTS; s++) begin
        active_pol_q[s]  <= '0;
        active_pid_q[s]  <= '0;
        active_ver_q[s]  <= '0;
        active_hash_q[s] <= '0;
        active_ep_q[s]   <= '0;
        active_addr_q[s] <= '0;
      end
      policy_load_fault_o         <= 1'b0;
      policy_missing_fault_o      <= '0;
      pmu_policy_install_cnt_o    <= '0;
      pmu_policy_invalidate_cnt_o <= '0;
    end else begin
      policy_load_fault_o    <= 1'b0;
      policy_missing_fault_o <= '0;

      // ---- 1. Trusted Loader -> staging stream ingest ----
      if (policy_load_valid_i && policy_load_ready_o) begin : load_word
        automatic logic [SU_W-1:0] idx;
        automatic logic [7:0] op;
        idx = SU_W'(load_idx);
        op  = policy_load_word_i[63:56];

        if (op == POL_OP_HEADER) begin
          st_valid[idx]    <= 1'b1;
          st_ready[idx]    <= 1'b0;
          st_poisoned[idx] <= 1'b0;
          st_pid[idx]      <= load_program_id_i;
          st_ver[idx]      <= load_version_i;
          st_hash[idx]     <= load_package_hash_i;
          st_epoch[idx]    <= load_program_epoch_i;
          st_addr[idx]     <= load_slot_addr_i;
          st_pol[idx]      <= '0;
          st_pol[idx].is_vme                <= policy_load_word_i[55];
          st_pol[idx].allow_interblock_vset <= policy_load_word_i[54];
          st_pol[idx].mode_count            <= policy_load_word_i[43:40];
          st_pol[idx].chain_count           <= policy_load_word_i[35:32];
          st_pol[idx].drain_whitelist       <= policy_load_word_i[31:24];
          st_pol[idx].wait_event_mask       <= policy_load_word_i[23:8];
          st_pol[idx].seed_method_mask      <= policy_load_word_i[7:0];
          if ((policy_load_word_i[47:40] > 8'(POL_MAX_MODES)) ||
              (policy_load_word_i[39:32] > 8'(POL_MAX_CHAINS))) begin
            st_poisoned[idx]    <= 1'b1;
            policy_load_fault_o <= 1'b1;
          end
        end else if (load_hit == SETUP_SLOTS) begin
          policy_load_fault_o <= 1'b1;
        end else begin
          unique case (op)
            POL_OP_MODE: begin
              if (!mode_word_legal(policy_load_word_i)) begin
                st_poisoned[idx]    <= 1'b1;
                policy_load_fault_o <= 1'b1;
              end else begin
                automatic int mi;
                mi = int'(policy_load_word_i[55:52]);
                st_pol[idx].modes[mi].valid   <= 1'b1;
                st_pol[idx].modes[mi].enabled <= policy_load_word_i[51];
                st_pol[idx].modes[mi].vtype   <= policy_load_word_i[50:42];
                st_pol[idx].modes[mi].mtype   <= policy_load_word_i[23:0];
              end
            end
            POL_OP_TRANS: begin
              automatic logic [7:0] fr, to;
              automatic logic       rst_f;
              fr    = policy_load_word_i[55:48];
              to    = policy_load_word_i[47:40];
              rst_f = policy_load_word_i[39];
              if ((32'(fr) >= POL_NUM_STATES) || (32'(to) >= POL_NUM_STATES) ||
                  ((fr == 8'(MODE_ST_CLEARED)) && (to >= 8'(MODE_ST_BASE)) && !rst_f)) begin
                st_poisoned[idx]    <= 1'b1;
                policy_load_fault_o <= 1'b1;
              end else begin
                st_pol[idx].trans_allowed[fr[3:0]][to[3:0]] <= 1'b1;
                st_pol[idx].trans_restore[fr[3:0]][to[3:0]] <= rst_f;
              end
            end
            POL_OP_CHAIN: begin
              automatic logic [7:0]  ci, cid;
              automatic logic [15:0] dmask;
              ci    = policy_load_word_i[55:48];
              cid   = policy_load_word_i[47:40];
              dmask = policy_load_word_i[39:24];
              if ((32'(ci) >= POL_MAX_CHAINS) || (dmask == 16'd0)) begin
                st_poisoned[idx]    <= 1'b1;
                policy_load_fault_o <= 1'b1;
              end else begin
                st_pol[idx].chains[ci[2:0]].valid           <= 1'b1;
                st_pol[idx].chains[ci[2:0]].chain_id        <= cid;
                st_pol[idx].chains[ci[2:0]].dst_tile_mask   <= dmask;
                st_pol[idx].chains[ci[2:0]].allow_first     <= policy_load_word_i[23];
                st_pol[idx].chains[ci[2:0]].allow_continue  <= policy_load_word_i[22];
                st_pol[idx].chains[ci[2:0]].allow_final     <= policy_load_word_i[21];
                st_pol[idx].chains[ci[2:0]].allow_single_ff <= policy_load_word_i[20];
                st_pol[idx].chains[ci[2:0]].seed_mask       <= policy_load_word_i[19:16];
              end
            end
            POL_OP_COMMIT: begin
              if (st_poisoned[idx]) begin
                st_ready[idx]       <= 1'b0;
                policy_load_fault_o <= 1'b1;
              end else begin
                st_ready[idx] <= 1'b1;
              end
            end
            default: begin
              st_poisoned[idx]    <= 1'b1;
              policy_load_fault_o <= 1'b1;
            end
          endcase
        end
      end : load_word

      // ---- 2. C039 install_service commit / invalidate synchronization ----
      begin : slot_sync_all
        automatic logic [31:0] add_inst, add_inv;
        add_inst = 32'd0;
        add_inv  = 32'd0;
        for (int s = 0; s < SLOTS; s++) begin : slot_sync
          automatic logic is_live_now;
          automatic logic [63:0]  spid, sver, sep, sadr;
          automatic logic [255:0] shash;
          is_live_now = is_resident_i[s] && is_ready_i[s] && is_slot_valid_i[s] && slot_ident_valid_i[s];
          spid  = slot_ident_pid_i[s*64 +: 64];
          sver  = slot_ident_ver_i[s*64 +: 64];
          shash = slot_ident_hash_i[s*256 +: 256];
          sep   = slot_ident_epoch_i[s*64 +: 64];
          sadr  = slot_ident_addr_i[s*64 +: 64];

          if (!is_live_now) begin
            if (active_pol_q[s].valid) begin
              active_pol_q[s] <= '0;
              add_inv = add_inv + 32'd1;
            end
          end else begin
            automatic logic same_active;
            same_active = active_pol_q[s].valid &&
                          (active_pid_q[s]  == spid)  &&
                          (active_ver_q[s]  == sver)  &&
                          (active_hash_q[s] == shash) &&
                          (active_ep_q[s]   == sep)   &&
                          (active_addr_q[s] == sadr);
            if (!same_active) begin
              automatic int sh;
              sh = find_staged(spid, sver, shash, sep, sadr);
              if ((sh != SETUP_SLOTS) && st_ready[sh] && !st_poisoned[sh]) begin
                active_pol_q[s]       <= st_pol[sh];
                active_pol_q[s].valid <= 1'b1;
                active_pid_q[s]       <= spid;
                active_ver_q[s]       <= sver;
                active_hash_q[s]      <= shash;
                active_ep_q[s]        <= sep;
                active_addr_q[s]      <= sadr;
                add_inst = add_inst + 32'd1;
              end else begin
                active_pol_q[s].valid     <= 1'b0;
                policy_missing_fault_o[s] <= 1'b1;
              end
            end
          end
        end : slot_sync
        pmu_policy_install_cnt_o    <= pmu_policy_install_cnt_o    + add_inst;
        pmu_policy_invalidate_cnt_o <= pmu_policy_invalidate_cnt_o + add_inv;
      end : slot_sync_all
    end
  end

endmodule
