// V4-24: Sequential occupancy-aware supply arbiter wrapper (CN_CU_V4_EXEC && CN_CU_MULTI).
// Implements VME_Cluster_Scheduler_v0.1.md §3 supply-hint steering between two live
// PRELOAD Contexts using authoritative cu_mapping and registered per-instance operand-store
// fill counts. Strictly Moore-separated through LeanHardware-proved cu_v4_supply_arb_gate:
// supply_hint_o depends ONLY on registered state (zero combinational loop across u_core),
// while arb_obs_i feeds strictly into streak_q / streak_ctx_q flip-flop D-inputs.
`timescale 1ns/1ps
module cu_v4_supply_arb #(
  parameter int INSTANCES  = 4,
  parameter int DEADBAND   = 1,
  parameter int MAX_STREAK = 7
) (
  input  logic                  clk,
  input  logic                  rst_n,
  input  logic [1:0]            live_i,
  input  logic [1:0]            cancel_i,
  input  logic [1:0]            stream_i,
  input  logic [1:0][63:0]      phase_id_i,
  input  logic [1:0][1:0][3:0]  mapping_i,
  input  logic [3:0][7:0]       inst_filled_i,
  input  logic [2:0]            arb_obs_i,
  output logic [1:0]            supply_hint_o
);
  logic [1:0][3:0] grant_mask;
  logic [1:0]      two_granted;
  logic [1:0][8:0] sum_filled;
  logic [1:0][7:0] avg_filled;

  for (genvar c = 0; c < 2; c++) begin : g_arb_ctx
    assign grant_mask[c] = mapping_i[c][0] | mapping_i[c][1];
    assign two_granted[c] = (|mapping_i[c][0]) && (|mapping_i[c][1]);
    always_comb begin
      sum_filled[c] = 9'd0;
      for (int i = 0; i < 4; i++) begin
        if ((i < INSTANCES) && grant_mask[c][i]) begin
          sum_filled[c] = sum_filled[c] + {1'b0, inst_filled_i[i]};
        end
      end
      avg_filled[c] = two_granted[c] ? sum_filled[c][8:1] : sum_filled[c][7:0];
    end
  end

  wire enable_w = live_i[0] && live_i[1] &&
                  !cancel_i[0] && !cancel_i[1] &&
                  stream_i[0] && stream_i[1] &&
                  (phase_id_i[0] != 64'd0) && (phase_id_i[1] != 64'd0) &&
                  (|grant_mask[0]) && (|grant_mask[1]);

  wire c0_behind = ({1'b0, avg_filled[0]} + 9'(DEADBAND)) <= {1'b0, avg_filled[1]};
  wire c1_behind = ({1'b0, avg_filled[1]} + 9'(DEADBAND)) <= {1'b0, avg_filled[0]};

  logic [2:0] streak_q;
  logic       streak_ctx_q;

  logic hint_valid_w, hint_ctx_w;
  logic next_streak_reset_w, next_streak_inc_w, next_streak_load1_w, next_streak_ctx_w;

  cu_v4_supply_arb_gate u_gate (
    .enable_i           (enable_w),
    .both_ready_i       (arb_obs_i[2]),
    .c0_behind_i        (c0_behind),
    .c1_behind_i        (c1_behind),
    .streak_ctx_i       (streak_ctx_q),
    .streak_at_max_i    (streak_q == 3'(MAX_STREAK)),
    .accept_i           (arb_obs_i[1]),
    .accept_ctx_i       (arb_obs_i[0]),
    .clear_i            (!rst_n),
    .hint_valid_o       (hint_valid_w),
    .hint_ctx_o         (hint_ctx_w),
    .next_streak_reset_o(next_streak_reset_w),
    .next_streak_inc_o  (next_streak_inc_w),
    .next_streak_load1_o(next_streak_load1_w),
    .next_streak_ctx_o  (next_streak_ctx_w)
  );

  assign supply_hint_o = {hint_valid_w, hint_ctx_w};

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      streak_q     <= 3'd0;
      streak_ctx_q <= 1'b0;
    end else if (next_streak_reset_w) begin
      streak_q     <= 3'd0;
      streak_ctx_q <= 1'b0;
    end else if (next_streak_load1_w) begin
      streak_q     <= 3'd1;
      streak_ctx_q <= next_streak_ctx_w;
    end else if (next_streak_inc_w) begin
      streak_q     <= streak_q + 3'd1;
      streak_ctx_q <= next_streak_ctx_w;
    end
  end
endmodule
