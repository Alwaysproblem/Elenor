// vme_flags_window.sv — C048 task-window flag evidence (CN_VME_NATIVE).
//
// Two INDEPENDENT ledgers are accumulated inside one Task window from the
// Core's real per-operation deltas, never by subtracting two sticky finals:
//   * RVV IEEE fflags (5) + vxsat, from the C043 per-retirement-lane deltas
//     (cn_flags_valid/tag/fflags/vxsat after owner decode);
//   * VME OF/NV only (FLG-01, mask 5'b10100), from the C046 per-block deltas
//     (cn_zvt_flags_valid/tag/fflags).
//
// The window opens on the real task start (launch entry, with the five-tuple
// identity and the Context generation captured at that edge), accepts only
// deltas whose owner slot AND generation match the open window, and latches one
// snapshot when the C033 reliable completion/end-drain window closes. It is
// cleared at the next task start, so two adjacent Tasks that set the same
// sticky bit are both recorded. A cancel/fault never publishes a successful
// VME snapshot; it only closes the window (isolation). A Context reset clears
// the open window but preserves already latched evidence.
`timescale 1ns/1ps
module vme_flags_window #(
  parameter int unsigned CONTEXT_COUNT = 2,
  parameter int unsigned RVV_LANES     = 8,
  parameter int unsigned VME_LANES     = 4,
  parameter int unsigned GEN_W         = 16,
  parameter int unsigned CTX_BITS      = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT)
) (
  input  logic                              clk_i,
  input  logic                              rst_ni,

  // ---- RVV per-operation deltas, owner-qualified ----
  input  logic [RVV_LANES-1:0]              rvv_delta_valid_i,
  input  logic [RVV_LANES-1:0][CTX_BITS-1:0] rvv_delta_ctx_i,
  input  logic [RVV_LANES-1:0][GEN_W-1:0]   rvv_delta_gen_i,
  input  logic [RVV_LANES-1:0][4:0]         rvv_delta_fflags_i,
  input  logic [RVV_LANES-1:0]              rvv_delta_vxsat_i,

  // ---- VME per-block deltas, owner-qualified ----
  input  logic [VME_LANES-1:0]              vme_delta_valid_i,
  input  logic [VME_LANES-1:0][CTX_BITS-1:0] vme_delta_ctx_i,
  input  logic [VME_LANES-1:0][GEN_W-1:0]   vme_delta_gen_i,
  input  logic [VME_LANES-1:0][4:0]         vme_delta_fflags_i,

  // ---- Task window control (real launch entry / C033 reliable completion) ----
  input  logic [CONTEXT_COUNT-1:0]          task_begin_valid_i,
  input  logic [CONTEXT_COUNT-1:0][GEN_W-1:0] task_begin_ctx_gen_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    task_begin_program_id_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    task_begin_program_version_i,
  input  logic [CONTEXT_COUNT-1:0][31:0]    task_begin_program_epoch_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]    task_begin_slot_addr_i,
  input  logic [CONTEXT_COUNT-1:0]          task_end_valid_i,
  input  logic [CONTEXT_COUNT-1:0]          task_end_ok_i,
  input  logic [CONTEXT_COUNT-1:0]          ctx_cancel_i,
  input  logic [CONTEXT_COUNT-1:0]          ctx_reset_i,

  // ---- latched evidence (level held until the next Task start) ----
  output logic [CONTEXT_COUNT-1:0]          snap_valid_o,
  output logic [CONTEXT_COUNT-1:0]          snap_ok_o,
  output logic [CONTEXT_COUNT-1:0]          snap_vme_valid_o,
  output logic [CONTEXT_COUNT-1:0][GEN_W-1:0] snap_ctx_gen_o,
  output logic [CONTEXT_COUNT-1:0][63:0]    snap_program_id_o,
  output logic [CONTEXT_COUNT-1:0][63:0]    snap_program_version_o,
  output logic [CONTEXT_COUNT-1:0][31:0]    snap_program_epoch_o,
  output logic [CONTEXT_COUNT-1:0][63:0]    snap_slot_addr_o,
  output logic [CONTEXT_COUNT-1:0][4:0]     snap_rvv_fflags_o,
  output logic [CONTEXT_COUNT-1:0]          snap_rvv_vxsat_o,
  output logic [CONTEXT_COUNT-1:0][4:0]     snap_vme_fflags_o,

  output logic [CONTEXT_COUNT-1:0]          window_open_o,
  output logic                              fault_o
);

  logic                       open_q     [CONTEXT_COUNT];
  logic                       cancelled_q[CONTEXT_COUNT];
  logic [GEN_W-1:0]           win_gen_q[CONTEXT_COUNT];
  logic [63:0]                win_pid_q[CONTEXT_COUNT];
  logic [63:0]                win_ver_q[CONTEXT_COUNT];
  logic [31:0]                win_ep_q [CONTEXT_COUNT];
  logic [63:0]                win_addr_q[CONTEXT_COUNT];
  logic [4:0]                 rvv_acc_q[CONTEXT_COUNT];
  logic                       vxsat_acc_q[CONTEXT_COUNT];
  logic [4:0]                 vme_acc_q[CONTEXT_COUNT];

  logic                       snap_valid_q[CONTEXT_COUNT];
  logic                       snap_ok_q   [CONTEXT_COUNT];
  logic                       snap_vme_q  [CONTEXT_COUNT];
  logic [GEN_W-1:0]           snap_gen_q  [CONTEXT_COUNT];
  logic [63:0]                snap_pid_q  [CONTEXT_COUNT];
  logic [63:0]                snap_ver_q  [CONTEXT_COUNT];
  logic [31:0]                snap_ep_q   [CONTEXT_COUNT];
  logic [63:0]                snap_addr_q [CONTEXT_COUNT];
  logic [4:0]                 snap_rvv_q  [CONTEXT_COUNT];
  logic                       snap_xs_q   [CONTEXT_COUNT];
  logic [4:0]                 snap_vme_q_f[CONTEXT_COUNT];

  logic                       fault_q;

  assign fault_o = fault_q;
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : g_obs
    assign snap_valid_o[c]       = snap_valid_q[c];
    assign snap_ok_o[c]          = snap_ok_q[c];
    assign snap_vme_valid_o[c]   = snap_vme_q[c];
    assign snap_ctx_gen_o[c]     = snap_gen_q[c];
    assign snap_program_id_o[c]  = snap_pid_q[c];
    assign snap_program_version_o[c] = snap_ver_q[c];
    assign snap_program_epoch_o[c]   = snap_ep_q[c];
    assign snap_slot_addr_o[c]   = snap_addr_q[c];
    assign snap_rvv_fflags_o[c]  = snap_rvv_q[c];
    assign snap_rvv_vxsat_o[c]   = snap_xs_q[c];
    assign snap_vme_fflags_o[c]  = snap_vme_q_f[c];
    assign window_open_o[c]      = open_q[c];
  end

  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      fault_q <= 1'b0;
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        open_q[c]      <= 1'b0;
        cancelled_q[c] <= 1'b0;
        win_gen_q[c]   <= '0;
        win_pid_q[c]   <= '0;
        win_ver_q[c]   <= '0;
        win_ep_q[c]    <= '0;
        win_addr_q[c]  <= '0;
        rvv_acc_q[c]   <= '0;
        vxsat_acc_q[c] <= 1'b0;
        vme_acc_q[c]   <= '0;
        snap_valid_q[c]<= 1'b0;
        snap_ok_q[c]   <= 1'b0;
        snap_vme_q[c]  <= 1'b0;
        snap_gen_q[c]  <= '0;
        snap_pid_q[c]  <= '0;
        snap_ver_q[c]  <= '0;
        snap_ep_q[c]   <= '0;
        snap_addr_q[c] <= '0;
        snap_rvv_q[c]  <= '0;
        snap_xs_q[c]   <= 1'b0;
        snap_vme_q_f[c]<= '0;
      end
    end else begin
      fault_q <= 1'b0;

      for (int c = 0; c < CONTEXT_COUNT; c++) begin : ctx_update
        logic [4:0] rvv_next, vme_next;
        logic sat_next;
        rvv_next = rvv_acc_q[c];
        vme_next = vme_acc_q[c];
        sat_next = vxsat_acc_q[c];
        // A Context reset closes the open window but preserves latched evidence:
        // the snapshot is latched before reset can clear the Core ledgers.
        if (ctx_reset_i[c]) begin
          open_q[c]      <= 1'b0;
          cancelled_q[c] <= 1'b0;
        end

        // Task start: clear the previous snapshot (held until this edge) and
        // open a fresh window bound to the real generation/identity.
        if (task_begin_valid_i[c] && !ctx_reset_i[c]) begin
          if (open_q[c]) fault_q <= 1'b1;  // overlapping Task: never merge windows
          open_q[c]      <= 1'b1;
          cancelled_q[c] <= 1'b0;
          win_gen_q[c]   <= task_begin_ctx_gen_i[c];
          win_pid_q[c]   <= task_begin_program_id_i[c];
          win_ver_q[c]   <= task_begin_program_version_i[c];
          win_ep_q[c]    <= task_begin_program_epoch_i[c];
          win_addr_q[c]  <= task_begin_slot_addr_i[c];
          rvv_acc_q[c]   <= '0;
          vxsat_acc_q[c] <= 1'b0;
          vme_acc_q[c]   <= '0;
          snap_valid_q[c]<= 1'b0;
          snap_ok_q[c]   <= 1'b0;
          snap_vme_q[c]  <= 1'b0;
        end

        // Cancel isolation: close without publishing a success snapshot.
        // Remember that this window was cancelled so the matching RETIRE
        // pulse (after endpoint leaves T_RUNNING and drops ctx_cancel_i)
        // retires silently without raising a spurious unmatched-end fault.
        if (ctx_cancel_i[c] && !ctx_reset_i[c]) begin
          if (open_q[c]) cancelled_q[c] <= 1'b1;
          open_q[c] <= 1'b0;
        end

        // Per-operation accumulation (only the open window of this Context).
        if (open_q[c] && !ctx_reset_i[c] && !ctx_cancel_i[c] && !task_begin_valid_i[c]) begin : acc
          for (int l = 0; l < RVV_LANES; l++) begin
            if (rvv_delta_valid_i[l] &&
                (32'(rvv_delta_ctx_i[l]) == c) &&
                (rvv_delta_gen_i[l] == win_gen_q[c])) begin
              rvv_next |= rvv_delta_fflags_i[l];
              sat_next |= rvv_delta_vxsat_i[l];
            end
          end
          for (int l = 0; l < VME_LANES; l++) begin
            if (vme_delta_valid_i[l] &&
                (32'(vme_delta_ctx_i[l]) == c) &&
                (vme_delta_gen_i[l] == win_gen_q[c])) begin
              // FLG-01: VME exports OF (bit 2) and NV (bit 4) only.
              vme_next |= vme_delta_fflags_i[l] & 5'b10100;
            end
          end
          rvv_acc_q[c]   <= rvv_next;
          vxsat_acc_q[c] <= sat_next;
          vme_acc_q[c]   <= vme_next;
        end

        // C033 reliable completion/end-drain: latch once; then close.
        if (task_end_valid_i[c] && !ctx_reset_i[c] && !ctx_cancel_i[c]) begin
          if (cancelled_q[c]) begin
            // Legitimate RETIRE of an already-cancelled window: consume the
            // cancel record cleanly without publishing a snapshot or faulting.
            cancelled_q[c] <= 1'b0;
          end else begin
            if (!open_q[c]) fault_q <= 1'b1;
            snap_valid_q[c] <= 1'b1;
            snap_ok_q[c]    <= task_end_ok_i[c] && open_q[c];
            snap_vme_q[c]   <= task_end_ok_i[c] && open_q[c];
            snap_gen_q[c]   <= win_gen_q[c];
            snap_pid_q[c]   <= win_pid_q[c];
            snap_ver_q[c]   <= win_ver_q[c];
            snap_ep_q[c]    <= win_ep_q[c];
            snap_addr_q[c]  <= win_addr_q[c];
            snap_rvv_q[c]   <= rvv_next;
            snap_xs_q[c]    <= sat_next;
            snap_vme_q_f[c] <= vme_next;
            open_q[c]       <= 1'b0;
          end
        end
      end
    end
  end

endmodule
